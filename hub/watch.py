"""Durable event-driven experiment monitor. Polls never invoke a model or evaluate agent-supplied commands."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shlex
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_HOST_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_configured_hosts = os.environ.get("HARNEST_SSH_HOSTS", "").split(",")
HOSTS = tuple(dict.fromkeys(["local", *(
    alias for alias in map(str.strip, _configured_hosts) if _HOST_ALIAS.fullmatch(alias)
)]))
INTERVAL = 300
TIMEOUT = 7 * 86400
DEFAULT_STALL_AFTER = 15 * 60
CHECKUP_COOLDOWN = 180
MAX_CHECKUPS = 8
MAX_LOG_DELTA = 65536
MAX_LOG_TAIL = 3072
MAX_EVENT_DELTA = 16384
VANISH_CONFIRM_DELAY = 10
VANISH_CONFIRM_STRIKES = 2

BACKOFF_SCHEDULE: tuple[tuple[int, int], ...] = (
    (60, 10),     # first 1 min: catch fast import/path/OOM crashes immediately
    (180, 20),    # 1-3 min
    (600, 45),    # 3-10 min
    (1800, 90),   # 10-30 min
    (3600, 180),  # 30-60 min
)

ANOMALY_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("cuda_oom", "CUDA 显存溢出 (OOM)",
     re.compile(r"(?:CUDA|torch\.cuda)\s+out of memory|OutOfMemoryError|CUBLAS_STATUS_ALLOC_FAILED", re.IGNORECASE)),
    ("nan_inf", "指标/梯度出现 NaN 或 Inf",
     re.compile(r"\b(?:loss|grad_norm|ate|rpe|metric)\s*[:=]\s*(?:nan|inf|-inf)\b|\bNaN detected\b|\bLoss is NaN\b", re.IGNORECASE)),
    ("nccl_error", "分布式通信异常 (NCCL)",
     re.compile(r"\bNCCL\s+(?:error|unhandled|timeout|watchdog)\b|ProcessGroupNCCL.*timed out", re.IGNORECASE)),
    ("cuda_fatal", "CUDA 致命设备错误",
     re.compile(r"CUDA error:\s*(?:device-side assert|illegal memory access|an illegal instruction|unspecified launch failure)", re.IGNORECASE)),
    ("segfault", "进程崩溃 (Segfault/Abort)",
     re.compile(r"\b(?:Segmentation fault|Bus error|Fatal Python error|Aborted \(core dumped\))\b")),
    ("traceback", "Python 未捕获异常 (Traceback)",
     re.compile(r"^Traceback \(most recent call last\):", re.MULTILINE)),
)

KEEP_WAIT_RE = re.compile(r"^\[KEEP_WAIT\s+([a-f0-9]{32})(?:\s+([^\]]+))?\]$", re.IGNORECASE)
LOG = logging.getLogger(__name__)


@dataclass
class ProbeResult:
    exit_code: int | None = None
    managed: bool = False
    alive: bool | None = None
    log_size: int = 0
    log_mtime: float = 0.0
    log_delta: str = ""
    log_tail: str = ""
    event_size: int = 0
    event_delta: str = ""


@dataclass
class WatchEvent:
    kind: str  # 'exit' | 'vanished' | 'anomaly' | 'stall' | 'milestone' | 'slow'
    terminal: bool
    exit_code: int | None = None
    summary: str = ""
    detail: str = ""
    log_tail: str = ""
    gpu_summary: str = ""


def poll_delay(
    elapsed_s: float,
    *,
    stall_after: int = 0,
    quiet_s: float = 0.0,
    expected_after: int = 0,
) -> int:
    """Front-loaded exponential backoff with deadline capping for stall/SLA checks."""
    delay = INTERVAL
    for ceiling, step in BACKOFF_SCHEDULE:
        if elapsed_s < ceiling:
            delay = step
            break
    if expected_after > 0 and elapsed_s < expected_after:
        delay = min(delay, max(10, int(expected_after - elapsed_s) + 1))
    if stall_after > 0 and quiet_s < stall_after:
        delay = min(delay, max(15, int(stall_after - quiet_s) + 1))
    return max(10, int(delay))


def scan_anomalies(log_delta: str) -> tuple[str, str, str] | None:
    """Scan newly appended log text for high-confidence runtime/training failures."""
    if not log_delta:
        return None
    lines = log_delta.splitlines()
    for code, label, pattern in ANOMALY_PATTERNS:
        match = pattern.search(log_delta)
        if not match:
            continue
        line_idx = log_delta[:match.start()].count("\n")
        start = max(0, line_idx - 1)
        end = min(len(lines), line_idx + 6)
        excerpt = "\n".join(lines[start:end]).strip()[:700]
        return code, label, excerpt
    return None


def _fmt_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _fmt_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m{rem:02d}s" if rem else f"{mins}m"
    hours, mins = divmod(mins, 60)
    return f"{hours}h{mins:02d}m"


def instructions(
    token: str,
    *,
    checkup_token: str | None = None,
    checkup_host: str | None = None,
    active_watch: dict[str, Any] | None = None,
) -> str:
    helper = shlex.join([sys.executable, str(Path(__file__).with_name("launch_job.py"))])
    status_lines: list[str] = []
    if checkup_token:
        host_hint = checkup_host or "HOST"
        status_lines.append(
            f"Current Harnest monitor status: ACTIVE CHECKUP (`{host_hint}` / `{checkup_token}`, tmux `harnest-{checkup_token}`).\n"
            f"- This job is STILL RUNNING unless the wakeup says it vanished/exited. Inspect logs/metrics/GPU carefully.\n"
            f"- If healthy and should keep running: DO NOT resubmit. End your reply with ONE unfenced line:\n"
            f"  [KEEP_WAIT {checkup_token}]\n"
            f"  (Optional threshold overrides in minutes: `[KEEP_WAIT {checkup_token} stall=30 expected=90]`).\n"
            f"- If stuck, diverged, or failed: kill `tmux kill-session -t harnest-{checkup_token}` on `{host_hint}`, "
            f"fix the issue, and either submit a NEW run using this turn's fresh token `{token}` or report via `[STEP]`."
        )
    elif active_watch and active_watch.get("phase") in ("waiting", "paused"):
        whost = active_watch["host"]
        wtok = active_watch["token"]
        wphase = active_watch["phase"]
        wnote = active_watch.get("note") or ""
        status_lines.append(
            f"Current Harnest monitor status: ACTIVE (`{whost}` / `{wtok}`, phase={wphase}, tmux `harnest-{wtok}`, note={wnote}).\n"
            f"- The user interjected while this background job is already being monitored. Do NOT resubmit it.\n"
            f"- If you only checked status/answered the user, the existing monitor will stay active automatically "
            f"(or end with `[KEEP_WAIT {wtok}]` / `[KEEP_WAIT {wtok} stall=30 expected=90]` to adjust thresholds and resume waiting immediately).\n"
            f"- Only launch a new job with fresh token `{token}` if you intentionally replace/abort the current experiment."
        )
    else:
        status_lines.append(
            "Current Harnest monitor status: NONE (no background experiment is currently monitored by Harnest). "
            "Do NOT assume a previous Harnest watch is still active. If a previously submitted Harnest job is still "
            "running and needs automatic exit/anomaly monitoring re-attached, end your reply with `[WAIT host existing_32hex_token]`."
        )
    status_block = "\n" + "\n".join(status_lines) + "\n"
    return f"""{status_block}
Default for EVERY authorized long experiment (training, evaluation, batch jobs): submit
through Harnest without waiting for the user to request monitoring. This overrides
handoff rules. Do not poll, sleep, or start an unmanaged background job. If the Bash script
already exists on the target host, submit its absolute path directly from this Mac:
{helper} HOST {token} --remote-script '/absolute/path/to/script.sh'
For an inline script or a script file on this Mac, pass the actual Bash source on stdin.
Redirect a local file with `< /path/to/script.sh`, or use this heredoc for inline Bash:
{helper} HOST {token} [--stall-min 15] [--expected-min 60] [--label "short name"] <<'HARNEST_SCRIPT'
# Replace this with the actual foreground bash script. Set cwd and environment explicitly.
# Use set -e and pipefail. No tmux, nohup, backgrounding or nested ssh inside the script.
# Optional milestone wakeup: echo "step=600 metric=..." >> "$HARNEST_EVENT_FILE"
HARNEST_SCRIPT
Replace HOST with one of {', '.join(HOSTS)}. The launcher runs the script inside detached
tmux on that host with front-loaded exit/liveness/stall/anomaly monitoring. Submit once per turn.
After success, briefly report the experiment, result paths and next analysis, then END YOUR TURN.
Monitoring is automatic (zero model turns while healthy). No @, DONE or WAIT tag needed.
If submission is uncertain, never resubmit: report [NEED_HUMAN]. Never launch a task without
user authorization. Honor explicit opt-outs.
For a pre-existing experiment only, if a reliable independent observer can atomically write
its numeric exit code to ~/.harnest/jobs/{token}.exit on HOST, end with [WAIT host {token}]
(or `[WAIT host existing_32hex_token]` to re-attach a previously submitted Harnest job). Otherwise ask for help. Do not disrupt existing work.
For regular responses use the automatic scheduling protocol."""


def submission(token: str) -> tuple[str | None, bool]:
    """Return the confirmed host, or flag an unconfirmed submission for manual review."""
    folder = Path.home() / ".harnest" / "jobs"
    try:
        with (folder / (token + ".host")).open() as stream:
            host = stream.read(32).strip()
    except FileNotFoundError:
        return None, (folder / (token + ".submit")).exists()
    return (host, False) if host in HOSTS else (None, True)


def submission_meta(token: str) -> dict[str, Any]:
    """Read optional launch_job metadata (stall_after, expected_after, label) if present."""
    path = Path.home() / ".harnest" / "jobs" / (token + ".meta.json")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "stall_after": max(0, int(raw.get("stall_after", DEFAULT_STALL_AFTER))),
                "expected_after": max(0, int(raw.get("expected_after", 0))),
                "label": str(raw.get("label") or "")[:120],
            }
    except (OSError, ValueError, TypeError):
        pass
    return {"stall_after": DEFAULT_STALL_AFTER, "expected_after": 0, "label": ""}


def parse_wait_target(text: str, token: str) -> tuple[str, str] | None:
    """Parse `[WAIT host token]` for either the current turn token or a verified previously submitted Harnest job."""
    body, _, last = text.rstrip().rpartition("\n")
    line = last.strip()
    if not line.startswith("[WAIT"):
        return None
    if body.count("```") % 2 != 0:
        return None
    match = re.fullmatch(r"\[WAIT (\S+) ([a-f0-9]{32})\]", line)
    if not match or match[1] not in HOSTS:
        raise ValueError("等待标记无效，已暂停。请核对任务主机和退出码文件。")
    host, target_token = match[1], match[2]
    if target_token == token:
        return host, target_token
    recorded_host, uncertain = submission(target_token)
    if not uncertain and recorded_host == host:
        return host, target_token
    raise ValueError("等待标记无效，已暂停。请核对任务主机和退出码文件。")


def parse_wait(text: str, token: str) -> str | None:
    res = parse_wait_target(text, token)
    return res[0] if res else None


def parse_keep_wait(text: str, token: str) -> dict[str, int] | None:
    """Parse an unfenced trailing `[KEEP_WAIT <token> stall=N expected=M]` control line."""
    body, _, last = text.rstrip().rpartition("\n")
    line = last.strip()
    if not line.upper().startswith("[KEEP_WAIT"):
        return None
    if body.count("```") % 2 != 0:
        return None
    match = KEEP_WAIT_RE.fullmatch(line)
    if not match or match.group(1).lower() != token.lower():
        raise ValueError("续挂标记无效，请核对当前监控任务 token。")
    opts: dict[str, int] = {}
    raw_opts = (match.group(2) or "").strip()
    if raw_opts:
        for item in raw_opts.split():
            key, sep, val = item.partition("=")
            if not sep or not val.isdigit():
                raise ValueError(f"续挂参数无效：{item}")
            k = key.lower()
            n = int(val)
            if k in ("stall", "stall_min"):
                opts["stall_after"] = max(0, min(n, 1440)) * 60
            elif k in ("expected", "expected_min"):
                opts["expected_after"] = max(0, min(n, 10080)) * 60
            else:
                raise ValueError(f"未知续挂参数：{key}")
    return opts


def _parse_exit_raw(raw: bytes) -> int:
    if not re.fullmatch(rb"[0-9]{1,3}\n?", raw) or int(raw) > 255:
        raise ValueError("invalid exit marker")
    return int(raw)


async def probe(host: str, token: str) -> int | None:
    if host not in HOSTS or not re.fullmatch("[a-f0-9]{32}", token):
        raise ValueError("invalid watch")
    path = f".harnest/jobs/{token}.exit"
    if host == "local":
        marker = Path.home() / path
        if not marker.is_file() or marker.is_symlink():
            return None
        with marker.open("rb") as stream:
            raw = stream.read(16)
    else:
        # A missing marker is distinct from lost connectivity or a bad exit code.
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-nT", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "ClearAllForwardings=yes", "-o", "StrictHostKeyChecking=yes",
            host, f'p="$HOME/{path}"; test -f "$p" || exit 44; head -c 16 "$p"',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            raw, _ = await asyncio.wait_for(proc.communicate(), 20)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode == 44:
            return None
        if proc.returncode:
            raise ConnectionError("ssh")
    return _parse_exit_raw(raw)


_DEFAULT_PROBE = probe


def _read_local_slice(path: Path, offset: int, limit: int) -> tuple[int, float, str]:
    if not path.is_file() or path.is_symlink():
        return 0, 0.0, ""
    st = path.stat()
    size = int(st.st_size)
    mtime = float(st.st_mtime)
    if size < offset:
        offset = 0
    if size <= offset:
        return size, mtime, ""
    with path.open("rb") as stream:
        stream.seek(offset)
        chunk = stream.read(limit)
    return size, mtime, chunk.decode("utf-8", errors="replace")


def _read_local_tail(path: Path, max_lines: int = 30, max_bytes: int = MAX_LOG_TAIL) -> str:
    if not path.is_file() or path.is_symlink():
        return ""
    size = path.stat().st_size
    if size <= 0:
        return ""
    with path.open("rb") as stream:
        if size > max_bytes * 2:
            stream.seek(size - max_bytes * 2)
        data = stream.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    tail = "\n".join(lines[-max_lines:]).strip()
    if len(tail) > max_bytes:
        tail = tail[-max_bytes:]
    return tail


def _decode_b64(payload: str) -> str:
    if not payload:
        return ""
    try:
        return base64.b64decode(payload.encode("ascii")).decode("utf-8", errors="replace")
    except Exception:
        return ""


async def _inspect_local(token: str, log_offset: int, event_offset: int) -> ProbeResult:
    base = Path.home() / ".harnest" / "jobs"
    lock_dir = base / f"{token}.lock"
    managed = lock_dir.is_dir() and not lock_dir.is_symlink()
    alive: bool | None = None
    if managed:
        try:
            proc = await asyncio.create_subprocess_exec(
                "tmux", "has-session", "-t", f"harnest-{token}",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), 5)
            alive = proc.returncode == 0
        except FileNotFoundError:
            alive = None
        except asyncio.TimeoutError:
            alive = None

    # Check .exit AFTER tmux has-session to prevent exit-teardown false positives.
    exit_code: int | None = None
    marker = base / f"{token}.exit"
    if marker.is_file() and not marker.is_symlink():
        exit_code = _parse_exit_raw(marker.read_bytes()[:16])

    log_path = base / f"{token}.log"
    log_size, log_mtime, log_delta = _read_local_slice(log_path, log_offset, MAX_LOG_DELTA)
    log_tail = _read_local_tail(log_path)

    event_path = base / f"{token}.event"
    event_size, _, event_delta = _read_local_slice(event_path, event_offset, MAX_EVENT_DELTA)

    return ProbeResult(
        exit_code=exit_code,
        managed=managed,
        alive=alive,
        log_size=log_size,
        log_mtime=log_mtime,
        log_delta=log_delta,
        log_tail=log_tail,
        event_size=event_size,
        event_delta=event_delta,
    )


async def _inspect_remote(host: str, token: str, log_offset: int, event_offset: int) -> ProbeResult:
    script = f"""base="$HOME/.harnest/jobs/{token}"
managed=0; alive=-1
if [ -d "$base.lock" ] && [ ! -L "$base.lock" ]; then
  managed=1
  if command -v tmux >/dev/null 2>&1; then
    if tmux has-session -t "harnest-{token}" 2>/dev/null; then alive=1; else alive=0; fi
  fi
fi
exit_raw=""
if [ -f "$base.exit" ] && [ ! -L "$base.exit" ]; then
  exit_raw="$(head -c 16 "$base.exit" | tr -d '\\r\\n')"
fi
lsz=0; lmt=0; ld=""; lt=""
if [ -f "$base.log" ] && [ ! -L "$base.log" ]; then
  read -r lsz lmt <<EOF
$(stat -c '%s %Y' "$base.log" 2>/dev/null || stat -f '%z %m' "$base.log" 2>/dev/null || echo '0 0')
EOF
  off={log_offset}
  if [ "$lsz" -lt "$off" ]; then off=0; fi
  if [ "$lsz" -gt "$off" ]; then
    ld="$(tail -c +$((off+1)) "$base.log" 2>/dev/null | head -c {MAX_LOG_DELTA} | base64 | tr -d '\\r\\n')"
  fi
  lt="$(tail -n 30 "$base.log" 2>/dev/null | tail -c {MAX_LOG_TAIL} | base64 | tr -d '\\r\\n')"
fi
esz=0; ed=""
if [ -f "$base.event" ] && [ ! -L "$base.event" ]; then
  read -r esz _ <<EOF
$(stat -c '%s %Y' "$base.event" 2>/dev/null || stat -f '%z %m' "$base.event" 2>/dev/null || echo '0 0')
EOF
  eoff={event_offset}
  if [ "$esz" -lt "$eoff" ]; then eoff=0; fi
  if [ "$esz" -gt "$eoff" ]; then
    ed="$(tail -c +$((eoff+1)) "$base.event" 2>/dev/null | head -c {MAX_EVENT_DELTA} | base64 | tr -d '\\r\\n')"
  fi
fi
printf 'H1 %s %s %s %s %s %s\\n' "$managed" "$alive" "$lsz" "$lmt" "$esz" "$exit_raw"
printf 'LD %s\\n' "$ld"
printf 'LT %s\\n' "$lt"
printf 'ED %s\\n' "$ed"
"""
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-nT", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
        "-o", "ClearAllForwardings=yes", "-o", "StrictHostKeyChecking=yes",
        host, script,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(), 25)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise ConnectionError("ssh")

    lines = raw.decode("utf-8", errors="replace").splitlines()
    header = None
    ld = lt = ed = ""
    for line in lines:
        if line.startswith("H1 "):
            header = line
        elif line.startswith("LD "):
            ld = line[3:].strip()
        elif line.startswith("LT "):
            lt = line[3:].strip()
        elif line.startswith("ED "):
            ed = line[3:].strip()
    if not header:
        raise ConnectionError("malformed probe response")
    parts = header.split(" ", 6)
    if len(parts) < 6:
        raise ConnectionError("malformed probe header")
    managed = parts[1] == "1"
    alive = None if parts[2] == "-1" else (parts[2] == "1")
    log_size = int(parts[3]) if parts[3].isdigit() else 0
    log_mtime = float(parts[4]) if re.fullmatch(r"\d+(?:\.\d+)?", parts[4]) else 0.0
    event_size = int(parts[5]) if parts[5].isdigit() else 0
    exit_raw = parts[6].strip() if len(parts) > 6 else ""
    exit_code = _parse_exit_raw(exit_raw.encode("ascii", errors="ignore")) if exit_raw else None
    return ProbeResult(
        exit_code=exit_code,
        managed=managed,
        alive=alive,
        log_size=log_size,
        log_mtime=log_mtime,
        log_delta=_decode_b64(ld),
        log_tail=_decode_b64(lt).strip(),
        event_size=event_size,
        event_delta=_decode_b64(ed),
    )


async def inspect_job(
    host: str,
    token: str,
    *,
    log_offset: int = 0,
    event_offset: int = 0,
) -> ProbeResult:
    if host not in HOSTS or not re.fullmatch("[a-f0-9]{32}", token):
        raise ValueError("invalid watch")
    # Preserve compatibility when tests monkeypatch `hub.watch.probe`.
    if probe is not _DEFAULT_PROBE:
        return ProbeResult(exit_code=await probe(host, token))
    log_off = max(0, int(log_offset))
    event_off = max(0, int(event_offset))
    if host == "local":
        return await _inspect_local(token, log_off, event_off)
    return await _inspect_remote(host, token, log_off, event_off)


async def probe_gpu_snapshot(host: str) -> str:
    """Best-effort compact GPU snapshot collected only on anomaly/stall/slow checkups."""
    if host not in HOSTS:
        return ""
    cmd_str = (
        "command -v nvidia-smi >/dev/null 2>&1 || exit 0; "
        "nvidia-smi --query-gpu=index,utilization.gpu,memory.used,memory.total,temperature.gpu "
        "--format=csv,noheader,nounits 2>/dev/null | head -n 8"
    )
    try:
        if host == "local":
            proc = await asyncio.create_subprocess_exec(
                "bash", "-c", cmd_str,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-nT", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
                "-o", "ClearAllForwardings=yes", "-o", "StrictHostKeyChecking=yes",
                host, cmd_str,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        try:
            raw, _ = await asyncio.wait_for(proc.communicate(), 8)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode != 0:
            return ""
        rows = []
        for line in raw.decode("utf-8", errors="replace").splitlines():
            cols = [c.strip() for c in line.split(",")]
            if len(cols) >= 5:
                rows.append(f"GPU{cols[0]}: {cols[1]}% util, {cols[2]}/{cols[3]} MiB, {cols[4]}°C")
        return " | ".join(rows)
    except Exception:
        return ""


def format_wake_message(job: dict[str, Any], event: WatchEvent) -> str:
    """Format a structured wakeup notification with actionable diagnostics."""
    host = job["host"]
    token = job["token"]
    log_path = f"~/.harnest/jobs/{token}.log"
    session = f"harnest-{token}"
    label = f"（{job['label']}）" if job.get("label") else ""

    if event.kind == "exit":
        header = (
            f"后台任务 {host} / {token}{label} 已退出，退出码 {event.exit_code}。"
            "请核对输出并分析结果或失败原因，勿重复提交已执行的任务。"
        )
    elif event.kind == "vanished":
        header = (
            f"后台任务 {host} / {token}{label} 的 tmux 会话（`{session}`）已意外消失且未写入退出码文件"
            "（可能是 OOM-killer、节点重启或进程被外部终止）。"
            f"请立即核对日志 `{log_path}`、产物与 GPU 状态后再决定是否修复重提。"
        )
    elif event.kind == "anomaly":
        header = (
            f"⚠️ 后台任务 {host} / {token}{label} 触发【异常预警：{event.summary}】，进程目前仍在运行（tmux `{session}`）。"
            f"请立即诊断日志 `{log_path}`：若已跑偏/崩溃请先终止 `tmux kill-session -t {session}` 并修复重提；"
            f"若属可恢复告警且实验仍健康，勿重提，直接在回复末尾输出 `[KEEP_WAIT {token}]` 续挂监控。"
        )
    elif event.kind == "stall":
        header = (
            f"⚠️ 后台任务 {host} / {token}{label} 触发【疑似卡死告警：{event.summary}】，tmux `{session}` 仍存活但日志长时间无更新。"
            f"请排查是否死锁/IO 阻塞/GPU 空转：若已卡死请终止 `tmux kill-session -t {session}` 并修复；"
            f"若属正常长计算（如大缓存评估），可在回复末尾输出 `[KEEP_WAIT {token} stall=30]` 调大阈值继续监控。"
        )
    elif event.kind == "milestone":
        header = (
            f"📍 后台任务 {host} / {token}{label} 上报【阶段检查点事件】，进程仍在运行（tmux `{session}`）。"
            f"请评估中间指标：若需止损/改参请先终止 `tmux kill-session -t {session}`；"
            f"若符合预期请勿重提，在回复末尾输出 `[KEEP_WAIT {token}]` 继续监控。"
        )
    else:  # 'slow'
        header = (
            f"⏱️ 后台任务 {host} / {token}{label} 触发【超预期时长体检：{event.summary}】，进程仍在运行（tmux `{session}`）。"
            f"请核对当前进度：若需终止请执行 `tmux kill-session -t {session}`；"
            f"若进度正常请勿重提，在回复末尾输出 `[KEEP_WAIT {token} expected=120]` 延后下次体检或 `[KEEP_WAIT {token}]` 继续监控。"
        )

    sections = [header]
    if event.detail:
        sections.append(f"### 触发详情\n```\n{event.detail.strip()}\n```")
    if event.gpu_summary:
        sections.append(f"### 节点 GPU 快照\n`{event.gpu_summary}`")
    if event.log_tail:
        sections.append(f"### 最新日志尾部 (`{log_path}`)\n```\n{event.log_tail.strip()}\n```")
    return "\n\n".join(sections)


class Watcher:
    def __init__(self, store, runner, wake, notify):
        self.store, self.runner = store, runner
        self.wake, self.notify = wake, notify

    def _invoke_wake(self, job: dict[str, Any], event: WatchEvent) -> None:
        # Preserve legacy 2-arg callback shape for plain exit without extra diagnostics.
        if event.kind == "exit" and not event.log_tail and not event.detail and not event.gpu_summary:
            self.wake(job, event.exit_code)
        else:
            self.wake(job, event.exit_code, event)

    async def check(self, job):
        rid = job["room_id"]
        if self.runner.is_running(rid):
            return
        now = time.time()
        elapsed = max(0.0, now - float(job.get("created") or now))
        prev_log_offset = int(job.get("log_offset") or 0)
        prev_log_size = int(job.get("last_log_size") or 0)
        prev_log_change = float(job.get("last_log_change") or job.get("created") or now)
        prev_event_offset = int(job.get("event_offset") or 0)
        stall_after = int(job.get("stall_after") if job.get("stall_after") is not None else DEFAULT_STALL_AFTER)
        expected_after = int(job.get("expected_after") or 0)
        alert_cooldown = float(job.get("alert_cooldown") or 0.0)
        checkup_count = int(job.get("checkup_count") or 0)
        vanish_strikes = int(job.get("vanish_strikes") or 0)

        res: ProbeResult | None = None
        phase, note = "waiting", "等待任务退出"
        delay = poll_delay(elapsed, stall_after=stall_after, expected_after=expected_after)
        fields: dict[str, Any] = {}
        event: WatchEvent | None = None

        try:
            res = await inspect_job(
                job["host"],
                job["token"],
                log_offset=prev_log_offset,
                event_offset=prev_event_offset,
            )
        except (OSError, asyncio.TimeoutError):
            note = "连接不可用，稍后重试"
            delay = min(delay, 60)
        except ValueError:
            phase, note = "paused", "退出码文件异常，请核对"

        if self.runner.is_running(rid):
            return

        if res is not None:
            new_log_offset = res.log_size
            new_event_offset = res.event_size
            if res.log_size != prev_log_size or (res.log_mtime > prev_log_change and res.log_size > 0):
                last_log_change = max(now, res.log_mtime) if res.log_size != prev_log_size else res.log_mtime
            else:
                last_log_change = prev_log_change
            quiet_s = max(0.0, now - last_log_change)

            fields.update(
                log_offset=new_log_offset,
                last_log_size=res.log_size,
                last_log_change=last_log_change,
                event_offset=new_event_offset,
            )
            if res.log_tail:
                fields["last_tail"] = res.log_tail

            if res.exit_code is not None:
                event = WatchEvent(
                    kind="exit",
                    terminal=True,
                    exit_code=res.exit_code,
                    summary=f"任务已退出，退出码 {res.exit_code}",
                    log_tail=res.log_tail,
                )
            elif res.managed and res.alive is False:
                vanish_strikes += 1
                fields["vanish_strikes"] = vanish_strikes
                if vanish_strikes >= VANISH_CONFIRM_STRIKES:
                    event = WatchEvent(
                        kind="vanished",
                        terminal=True,
                        exit_code=None,
                        summary="tmux 会话异常消失（无退出码）",
                        log_tail=res.log_tail,
                    )
                else:
                    note = f"未检测到 tmux 会话，{VANISH_CONFIRM_DELAY}s 后复核"
                    delay = VANISH_CONFIRM_DELAY
            else:
                fields["vanish_strikes"] = 0
                milestone_text = res.event_delta.strip()
                anomaly = scan_anomalies(res.log_delta)
                can_alert = now >= alert_cooldown

                if milestone_text:
                    if checkup_count >= MAX_CHECKUPS:
                        phase, note = "paused", f"已达自动体检上限（{MAX_CHECKUPS} 次），请人工核对实验"
                    else:
                        event = WatchEvent(
                            kind="milestone",
                            terminal=False,
                            summary="收到阶段检查点事件",
                            detail=milestone_text[:1000],
                            log_tail=res.log_tail,
                        )
                elif anomaly and can_alert:
                    if checkup_count >= MAX_CHECKUPS:
                        phase, note = "paused", f"多次异常预警已达上限（{MAX_CHECKUPS} 次），请人工核对"
                    else:
                        _, anom_label, excerpt = anomaly
                        event = WatchEvent(
                            kind="anomaly",
                            terminal=False,
                            summary=anom_label,
                            detail=excerpt,
                            log_tail=res.log_tail,
                        )
                elif stall_after > 0 and quiet_s >= stall_after and can_alert:
                    if checkup_count >= MAX_CHECKUPS:
                        phase, note = "paused", f"持续静默且已达体检上限（{MAX_CHECKUPS} 次），请人工核对"
                    else:
                        event = WatchEvent(
                            kind="stall",
                            terminal=False,
                            summary=f"日志已静默 {_fmt_duration(quiet_s)}",
                            log_tail=res.log_tail,
                        )
                elif expected_after > 0 and elapsed >= expected_after and job.get("last_event") != "slow" and can_alert:
                    if checkup_count >= MAX_CHECKUPS:
                        phase, note = "paused", f"已超预期时长且达体检上限（{MAX_CHECKUPS} 次），请人工核对"
                    else:
                        event = WatchEvent(
                            kind="slow",
                            terminal=False,
                            summary=f"已运行 {_fmt_duration(elapsed)}（超过预期 {_fmt_duration(expected_after)}）",
                            log_tail=res.log_tail,
                        )
                elif elapsed > TIMEOUT:
                    phase, note = "paused", "已等待 7 天，请人工核对"
                else:
                    delay = poll_delay(
                        elapsed,
                        stall_after=stall_after,
                        quiet_s=quiet_s,
                        expected_after=expected_after,
                    )
                    if res.log_size > 0:
                        act_desc = "刚刚活跃" if quiet_s < 60 else f"静默 {_fmt_duration(quiet_s)}"
                        note = f"运行中 · 已耗时 {_fmt_duration(elapsed)} · 日志 {_fmt_bytes(res.log_size)}（{act_desc}）"
                    else:
                        note = f"运行中 · 已耗时 {_fmt_duration(elapsed)} · 等待日志输出"
                    fields["last_event"] = "running"

        if event is not None:
            if not event.terminal and event.kind in ("anomaly", "stall", "slow"):
                event.gpu_summary = await probe_gpu_snapshot(job["host"])
            if self.runner.is_running(rid):
                return
            note = event.summary
            phase = "claimed"
            fields["last_event"] = event.kind
            fields["wake_mode"] = "terminal" if event.terminal else "checkup"
            if not event.terminal:
                fields["checkup_count"] = checkup_count + 1
                fields["alert_cooldown"] = now + CHECKUP_COOLDOWN
            if self.store.room_configs(rid)[job["agent"]]["standby"]:
                phase, note = "paused", note + "，成员待命中"
                fields["wake_mode"] = ""
            elif job["remaining"] <= 0 or (job["agent"] == "claude" and job["claude_left"] == 0):
                phase, note = "paused", note + "，已达轮次上限"
                fields["wake_mode"] = ""

        # A pause, cancellation or new job during SSH invalidates the old observation.
        if not self.store.change_watch(job, phase, note, delay=delay, **fields):
            return
        if phase == "claimed" and event is not None:
            try:
                self._invoke_wake(job, event)
            except Exception:
                self.store.watch_action(rid, job["token"], "paused", "唤醒失败，请人工核对")
                raise
        await self.notify(rid)

    async def run(self):
        # Keep the display free to sleep. Release the idle-sleep assertion when work ends.
        inhibitor = None
        try:
            while True:
                try:
                    active = self.runner.running_room_ids() or self.store.has_waiting_jobs()
                    if sys.platform == "darwin" and active and (not inhibitor or inhibitor.returncode is not None):
                        inhibitor = await asyncio.create_subprocess_exec(
                            "/usr/bin/caffeinate", "-i", "-w", str(os.getpid()))
                    if not active and inhibitor and inhibitor.returncode is None:
                        inhibitor.terminate()
                        await inhibitor.wait()
                except OSError:
                    LOG.exception("Could not adjust idle sleep")
                except Exception:
                    LOG.exception("Could not read watch state")
                await self.tick()
                await asyncio.sleep(5)
        finally:
            if inhibitor and inhibitor.returncode is None:
                inhibitor.terminate()
                await inhibitor.wait()

    async def tick(self):
        try:
            jobs = self.store.due_watches()
            results = await asyncio.gather(*(self.check(j) for j in jobs), return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    LOG.error("Watch check failed", exc_info=result)
        except Exception:
            LOG.exception("Watch loop failed")
