"""CLI helper used by an authorized agent on the Mac. No HTTP command endpoint."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath

if __package__:
    from .watch import DEFAULT_STALL_AFTER, HOSTS
else:
    from watch import DEFAULT_STALL_AFTER, HOSTS


def _clamp_minutes(value: int, maximum: int) -> int:
    return max(0, min(int(value), maximum)) * 60


def launch(
    host: str,
    token: str,
    script: str,
    *,
    stall_after: int = DEFAULT_STALL_AFTER,
    expected_after: int = 0,
    label: str = "",
) -> None:
    if host not in HOSTS or not re.fullmatch(r"[0-9a-f]{32}", token) or not script.strip():
        raise ValueError("Expected an allowed host, a fresh turn token and a foreground script on stdin")
    folder = Path.home() / ".harnest" / "jobs"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt = folder / (token + ".host")
    if receipt.exists():
        raise RuntimeError("Already submitted. Do not launch a second job for this turn.")
    # Atomic reservation on the execution host protects against CLI retries and lost SSH replies.
    wrapper = f'''umask 077
d="$HOME/.harnest/jobs"
mkdir -p "$d" || exit 1
base="$d/{token}"
mkdir "$base.lock" || exit 1
cat > "$base.run" || exit 1
tmux new-session -d -s harnest-{token} bash -c '
export HARNEST_TOKEN="{token}"
export HARNEST_EVENT_FILE="$HOME/.harnest/jobs/{token}.event"
export HARNEST_LOG_FILE="$HOME/.harnest/jobs/{token}.log"
base="$HOME/.harnest/jobs/{token}"
rc=0
bash "$base.run" > "$base.log" 2>&1 || rc=$?
rm -f "$base.run"
printf "%s\\n" "$rc" > "$base.tmp" && mv "$base.tmp" "$base.exit"
exit "$rc"
'
'''
    command = ["bash", "-c", wrapper]
    if host != "local":
        command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                   "-o", "ClearAllForwardings=yes", "-o", "StrictHostKeyChecking=yes",
                   host, shlex.join(command)]
    # Do not pass the script in argv or store its contents in the room database.
    lock = folder / (token + ".submit")
    with lock.open("x") as reservation:
        reservation.write(host)
    subprocess.run(command, input=script, text=True, check=True, timeout=45)
    meta_tmp = folder / (token + ".meta.tmp")
    meta_path = folder / (token + ".meta.json")
    meta_tmp.write_text(
        json.dumps(
            {
                "host": host,
                "stall_after": max(0, int(stall_after)),
                "expected_after": max(0, int(expected_after)),
                "label": (label or "").strip()[:120],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    os.replace(meta_tmp, meta_path)
    os.replace(lock, receipt)
    notes = []
    if stall_after > 0:
        notes.append(f"stall>{stall_after // 60}m")
    if expected_after > 0:
        notes.append(f"expected>{expected_after // 60}m")
    cfg = f" ({', '.join(notes)})" if notes else ""
    print(
        f"Submitted on {host}{cfg}. Log: ~/.harnest/jobs/{token}.log | "
        f"Events: ~/.harnest/jobs/{token}.event. Harnest will monitor after your reply."
    )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="launch_job.py",
        description="Launch a foreground experiment script under Harnest tmux monitoring.",
    )
    parser.add_argument("host", help=f"Target host ({', '.join(HOSTS)})")
    parser.add_argument("token", help="32-char hex turn token")
    parser.add_argument("--remote-script", metavar="PATH",
                        help="Run an existing Bash script at this absolute path on the target host instead of reading stdin")
    parser.add_argument("--stall-min", type=int, default=DEFAULT_STALL_AFTER // 60,
                        help="Alert if log is quiet for N minutes (0 disables; default 15)")
    parser.add_argument("--expected-min", type=int, default=0,
                        help="Mid-run SLA checkup after N minutes if still running (0 disables)")
    parser.add_argument("--label", default="", help="Optional short human-readable experiment label")
    args = parser.parse_args(argv)
    if args.remote_script is not None and not PurePosixPath(args.remote_script).is_absolute():
        parser.error("--remote-script requires an absolute path on the target host")
    return args


if __name__ == "__main__":
    args = _parse_args(sys.argv[1:])
    script = (
        sys.stdin.read()
        if args.remote_script is None
        else shlex.join(["exec", "bash", "--", args.remote_script]) + "\n"
    )
    launch(
        args.host,
        args.token,
        script,
        stall_after=_clamp_minutes(args.stall_min, 1440),
        expected_after=_clamp_minutes(args.expected_min, 10080),
        label=args.label,
    )
