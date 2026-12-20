"""Plastic Memory: per-agent session checkpoints, rollback, UUID forking, and memory bridges."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from hub.config import AGENTS
from hub.progress import resolve_goal_history
from hub.squads import SquadRegistry

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
DEFAULT_AUTO_KEEP = 12
LARGE_SNAPSHOT_BYTES = 10 * 1024 * 1024
LARGE_AUTO_KEEP = 6
MAX_BRIDGE_CHARS = 3400


def checkpoint_root() -> Path:
    override = os.getenv("HARNEST_CHECKPOINT_DIR")
    return Path(override).expanduser() if override else (Path.home() / ".harnest" / "checkpoints")


def claude_projects_root() -> Path:
    override = os.getenv("HARNEST_CLAUDE_PROJECTS_DIR")
    return Path(override).expanduser() if override else (Path.home() / ".claude" / "projects")


def codex_sessions_root() -> Path:
    override = os.getenv("HARNEST_CODEX_SESSIONS_DIR")
    return Path(override).expanduser() if override else (Path.home() / ".codex" / "sessions")


def _safe_sid(session_id: str | None) -> str | None:
    if not session_id or not isinstance(session_id, str):
        return None
    clean = session_id.strip()
    return clean if SESSION_ID_RE.fullmatch(clean) else None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_text(dest: Path, content: str, mode: int = 0o600) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, dest)


def _atomic_copy(src: Path, dest: Path, mode: int = 0o600) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp"
    shutil.copy2(src, tmp)
    os.chmod(tmp, mode)
    os.replace(tmp, dest)


def find_transcript(agent_id: str, session_id: str | None) -> tuple[Path | None, str]:
    """Locate the native CLI transcript file on disk for an agent session."""
    sid = _safe_sid(session_id)
    if not sid:
        return None, "bridge_only"

    if agent_id == "claude":
        root = claude_projects_root()
        if not root.is_dir():
            return None, "bridge_only"
        hits = [
            p for p in root.rglob(f"{sid}.jsonl")
            if p.is_file() and not p.is_symlink()
        ]
        if not hits:
            return None, "bridge_only"
        hits.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return hits[0], "claude_jsonl"

    if agent_id == "gpt":
        root = codex_sessions_root()
        if not root.is_dir():
            return None, "bridge_only"
        hits = [
            p for p in root.rglob(f"rollout-*-{sid}.jsonl")
            if p.is_file() and not p.is_symlink()
        ]
        if not hits:
            return None, "bridge_only"
        hits.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return hits[0], "codex_jsonl"

    return None, "bridge_only"


def build_memory_bridge(
    store,
    room_id: str,
    agent_id: str,
    up_to_msg_id: int,
    *,
    label: str = "",
    summary: str = "",
) -> str:
    """Synthesize a compact, high-signal context bridge up to `up_to_msg_id`."""
    room = store.get_room(room_id)
    if not room:
        return ""
    all_msgs = store.list_messages(room_id)
    scoped = [
        m for m in all_msgs
        if (up_to_msg_id <= 0 or int(m["id"]) <= int(up_to_msg_id))
        and not (m.get("meta") or {}).get("stop_reason")
    ]
    goal, _since, history = resolve_goal_history(room, scoped)
    prof = AGENTS.get(agent_id)
    agent_name = prof.name if prof else agent_id

    lines: list[str] = [
        f"### Plastic Memory Bridge for {agent_name} (Room `{room_id}` · up to message #{up_to_msg_id})"
    ]
    if label:
        lines.append(f"- Checkpoint label: {label}")
    if summary:
        lines.append(f"- Checkpoint summary: {summary}")
    if goal:
        lines.append(f"- Active room goal: {' '.join(goal.split())[:500]}")
    if room.get("repo_path"):
        lines.append(
            f"- Workspace: `{room['repo_path']}` (full worklog archived at `.collab/{room_id}/WORKLOG.md`)"
        )

    if history:
        lines.append("\n#### Key Recorded Steps up to Checkpoint")
        for item in history[-6:]:
            st = (item.get("meta") or {}).get("step") or {}
            finding = " ".join(str(st.get("finding") or "").split())[:220]
            evidence = " ".join(str(st.get("evidence") or "").split())[:140]
            ev_part = f" | evidence: {evidence}" if evidence else ""
            lines.append(f"- [#{item['id']} {item['sender']}] {finding}{ev_part}")

    non_sys = [m for m in scoped if m["sender"] != "system"]
    if non_sys:
        lines.append("\n#### Recent Messages up to Checkpoint")
        for item in non_sys[-4:]:
            snippet = " ".join(str(item.get("content") or "").split())[:340]
            lines.append(f"- [#{item['id']} {item['sender']}]: {snippet}")

    text = "\n".join(lines).strip()
    if len(text) > MAX_BRIDGE_CHARS:
        text = text[:MAX_BRIDGE_CHARS - 45].rstrip() + "\n... [bridge truncated; inspect WORKLOG.md]"
    return text


def _sync_squad_session(
    room: dict[str, Any],
    agent_id: str,
    session_id: str | None,
    registry: SquadRegistry | None = None,
) -> None:
    squad_id = room.get("squad_id")
    if not squad_id:
        return
    reg = registry or SquadRegistry()
    try:
        squad = reg.load(squad_id)
    except FileNotFoundError:
        return
    agents_cfg = squad.setdefault("agents", {})
    agents_cfg.setdefault(agent_id, {})["session_id"] = session_id
    reg.save(squad)


def _remove_snapshot_dir(snapshot_path: str) -> None:
    if not snapshot_path:
        return
    try:
        root = checkpoint_root().resolve()
        target = Path(snapshot_path).resolve()
        cp_dir = target if target.is_dir() else target.parent
        if cp_dir != root and cp_dir.is_relative_to(root) and cp_dir.exists():
            shutil.rmtree(cp_dir, ignore_errors=True)
    except OSError:
        pass


def prune_auto_checkpoints(store, room_id: str, agent_id: str) -> int:
    """Keep rolling window of unpinned auto/pre_restore checkpoints; never delete pinned or manual ones."""
    rows = store.list_checkpoints(room_id, agent_id=agent_id, limit=200)
    unpinned_auto = [r for r in rows if not r["pinned"] and r["kind"] != "manual"]
    if not unpinned_auto:
        return 0
    # Use a tighter retention cap if this agent's snapshots are large (>10 MB, e.g. Codex rollouts).
    is_large = any(int(r.get("size_bytes") or 0) > LARGE_SNAPSHOT_BYTES for r in unpinned_auto[:3])
    keep = LARGE_AUTO_KEEP if is_large else DEFAULT_AUTO_KEEP
    removed = 0
    for stale in unpinned_auto[keep:]:
        deleted = store.delete_checkpoint(stale["id"])
        if deleted:
            _remove_snapshot_dir(deleted.get("snapshot_path") or "")
            removed += 1
    return removed


def capture_checkpoint(
    store,
    room_id: str,
    agent_id: str,
    *,
    kind: str = "auto",
    pinned: bool = False,
    label: str = "",
    session_id: str | None = None,
    cursor_msg_id: int | None = None,
    turn_count: int | None = None,
    model: str = "",
    effort: str = "",
    summary: str = "",
    parent_id: str | None = None,
) -> dict[str, Any]:
    """Capture a durable checkpoint (native transcript snapshot + memory bridge + manifest)."""
    room = store.get_room(room_id)
    if not room:
        raise KeyError(f"Unknown room: {room_id}")
    if agent_id not in AGENTS:
        raise ValueError(f"Unknown agent: {agent_id}")

    states = store.get_agent_states(room_id)
    st = states.get(agent_id) or {}
    cfgs = store.room_configs(room_id)
    cfg = cfgs.get(agent_id) or {}

    sid = session_id if session_id is not None else st.get("session_id")
    cur_id = int(cursor_msg_id if cursor_msg_id is not None else (st.get("cursor_msg_id") or 0))
    turns = int(turn_count if turn_count is not None else (room.get("turn_count") or 0))
    mdl = model or cfg.get("model") or ""
    eff = effort or cfg.get("effort") or ""

    source_file, snap_kind = find_transcript(agent_id, sid)
    sha = _sha256_file(source_file) if source_file else ""
    size_bytes = int(source_file.stat().st_size) if source_file else 0

    # Avoid creating duplicate consecutive auto/pre_restore checkpoints when nothing changed.
    if kind in ("auto", "pre_restore") and not pinned:
        existing = store.list_checkpoints(room_id, agent_id=agent_id, limit=5)
        for prev in existing:
            if (
                prev["session_id"] == sid
                and int(prev["cursor_msg_id"]) == cur_id
                and (prev.get("sha256") or "") == sha
            ):
                return prev

    cp_id = f"cp-{uuid.uuid4().hex[:10]}"
    cp_dir = checkpoint_root() / room_id / agent_id / cp_id
    cp_dir.mkdir(parents=True, exist_ok=True)

    snapshot_path = ""
    source_path = ""
    if source_file:
        dest_file = cp_dir / source_file.name
        _atomic_copy(source_file, dest_file)
        snapshot_path = str(dest_file)
        source_path = str(source_file)

    bridge_text = build_memory_bridge(
        store, room_id, agent_id, cur_id, label=label, summary=summary
    )
    bridge_path = cp_dir / "bridge.md"
    if bridge_text:
        _atomic_write_text(bridge_path, bridge_text)
        if not snapshot_path:
            snapshot_path = str(bridge_path)
            size_bytes = bridge_path.stat().st_size

    cp = store.add_checkpoint(
        checkpoint_id=cp_id,
        room_id=room_id,
        agent_id=agent_id,
        kind=kind,
        pinned=pinned,
        label=label or (f"第 {turns} 轮存档" if kind == "manual" else ""),
        session_id=sid,
        cursor_msg_id=cur_id,
        turn_count=turns,
        model=mdl,
        effort=eff,
        summary=summary or (st.get("detail") or ""),
        snapshot_kind=snap_kind,
        snapshot_path=snapshot_path,
        source_path=source_path,
        size_bytes=size_bytes,
        sha256=sha,
        parent_id=parent_id,
    )

    manifest = {
        **cp,
        "bridge_path": str(bridge_path) if bridge_path.exists() else "",
        "saved_iso": datetime.fromtimestamp(cp["created_at"]).isoformat(timespec="seconds"),
    }
    _atomic_write_text(cp_dir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    prune_auto_checkpoints(store, room_id, agent_id)
    return cp


def _fork_claude_jsonl(snapshot: Path, source_path: Path, old_sid: str) -> tuple[str, Path]:
    new_sid = str(uuid.uuid4())
    dest = source_path.parent / f"{new_sid}.jsonl"
    out_lines: list[str] = []
    with snapshot.open("r", encoding="utf-8", errors="replace") as stream:
        for raw in stream:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                out_lines.append(raw.rstrip("\n"))
                continue
            if isinstance(obj, dict) and obj.get("sessionId") == old_sid:
                obj["sessionId"] = new_sid
            out_lines.append(json.dumps(obj, ensure_ascii=False))
    _atomic_write_text(dest, "\n".join(out_lines) + ("\n" if out_lines else ""))
    return new_sid, dest


def _fork_codex_jsonl(snapshot: Path, source_path: Path, old_sid: str) -> tuple[str, Path]:
    new_sid = str(uuid.uuid4())
    stamp = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    dest = source_path.parent / f"rollout-{stamp}-{new_sid}.jsonl"
    out_lines: list[str] = []
    with snapshot.open("r", encoding="utf-8", errors="replace") as stream:
        for raw in stream:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                out_lines.append(raw.rstrip("\n"))
                continue
            if isinstance(obj, dict) and obj.get("type") == "session_meta":
                payload = obj.get("payload")
                if isinstance(payload, dict):
                    payload["id"] = new_sid
                    payload["session_id"] = new_sid
                    payload["forked_from_id"] = old_sid
            out_lines.append(json.dumps(obj, ensure_ascii=False))
    _atomic_write_text(dest, "\n".join(out_lines) + ("\n" if out_lines else ""))
    return new_sid, dest


def _load_checkpoint_bridge(store, cp: dict[str, Any]) -> str:
    snap = cp.get("snapshot_path") or ""
    if snap:
        p = Path(snap)
        bridge = p if p.name == "bridge.md" else (p.parent / "bridge.md")
        if bridge.is_file() and not bridge.is_symlink():
            txt = bridge.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                return txt
    return build_memory_bridge(
        store,
        cp["room_id"],
        cp["agent_id"],
        int(cp["cursor_msg_id"]),
        label=cp.get("label") or "",
        summary=cp.get("summary") or "",
    )


def apply_checkpoint(
    store,
    room_id: str,
    agent_id: str,
    checkpoint_id: str,
    *,
    mode: str = "fork",
    cursor_msg_id: int | None = None,
    registry: SquadRegistry | None = None,
) -> dict[str, Any]:
    """Restore or fork an agent's session state from a saved checkpoint."""
    if mode not in ("fork", "restore"):
        raise ValueError("mode 仅支持 fork 或 restore")
    room = store.get_room(room_id)
    if not room:
        raise KeyError("房间不存在")
    cp = store.get_checkpoint(checkpoint_id)
    if not cp or cp["room_id"] != room_id or cp["agent_id"] != agent_id:
        raise KeyError("存档点不存在或不属于该成员")

    # Save a reversible pre_restore backup before mutating the agent's live state.
    current_st = store.get_agent_states(room_id).get(agent_id) or {}
    safety_cp = None
    if current_st.get("session_id") or int(current_st.get("cursor_msg_id") or 0) > 0:
        try:
            safety_cp = capture_checkpoint(
                store,
                room_id,
                agent_id,
                kind="pre_restore",
                label="回退前自动保护点",
                summary=current_st.get("detail") or "",
            )
        except OSError:
            safety_cp = None

    target_cursor = int(cp["cursor_msg_id"] if cursor_msg_id is None else max(0, cursor_msg_id))
    snap_kind = cp.get("snapshot_kind") or "none"
    snap_path = Path(cp["snapshot_path"]) if cp.get("snapshot_path") else None
    src_path = Path(cp["source_path"]) if cp.get("source_path") else None
    has_jsonl = bool(
        snap_kind in ("claude_jsonl", "codex_jsonl")
        and snap_path
        and snap_path.is_file()
        and not snap_path.is_symlink()
        and src_path
    )

    new_sid: str | None = cp.get("session_id")
    bridge = ""
    strategy = mode

    if mode == "fork":
        if has_jsonl and snap_kind == "claude_jsonl" and cp.get("session_id"):
            new_sid, _dest = _fork_claude_jsonl(snap_path, src_path, cp["session_id"])
            strategy = "claude_fork_jsonl"
        elif has_jsonl and snap_kind == "codex_jsonl" and cp.get("session_id"):
            new_sid, _dest = _fork_codex_jsonl(snap_path, src_path, cp["session_id"])
            strategy = "codex_fork_jsonl"
        else:
            new_sid = None
            bridge = _load_checkpoint_bridge(store, cp)
            strategy = "bridge_fork"
    else:  # restore in-place
        if has_jsonl and src_path:
            _atomic_copy(snap_path, src_path)
            strategy = f"{snap_kind}_restore"
        elif cp.get("session_id"):
            strategy = "session_rebind"
        else:
            bridge = _load_checkpoint_bridge(store, cp)
            strategy = "bridge_restore"

    label_part = cp.get("label") or f"第 {cp['turn_count']} 轮"
    if new_sid:
        action_verb = "分叉新会话" if mode == "fork" else "原位回退"
        detail = f"已从「{label_part}」{action_verb} {new_sid[:8]}…（游标 #{target_cursor}）"
    else:
        detail = f"已从「{label_part}」以记忆桥接开新会话（游标 #{target_cursor}）"

    updated_state = store.set_agent_state(
        room_id,
        agent_id,
        status="idle",
        detail=detail,
        session_id=new_sid,
        cursor_msg_id=target_cursor,
        memory_bridge=bridge,
    )
    _sync_squad_session(room, agent_id, new_sid, registry=registry)
    return {
        "state": updated_state,
        "checkpoint": cp,
        "safety_checkpoint": safety_cp,
        "mode": mode,
        "strategy": strategy,
        "new_session_id": new_sid,
        "cursor_msg_id": target_cursor,
    }


def reset_agent_memory(
    store,
    room_id: str,
    agent_id: str,
    *,
    rollback_messages: int = 6,
    with_bridge: bool = True,
    registry: SquadRegistry | None = None,
) -> dict[str, Any]:
    """Start a fresh session for one agent, auto-saving a safety checkpoint first."""
    room = store.get_room(room_id)
    if not room:
        raise KeyError("房间不存在")
    if agent_id not in AGENTS:
        raise ValueError("未知成员")

    current_st = store.get_agent_states(room_id).get(agent_id) or {}
    safety_cp = None
    if current_st.get("session_id") or int(current_st.get("cursor_msg_id") or 0) > 0:
        try:
            safety_cp = capture_checkpoint(
                store,
                room_id,
                agent_id,
                kind="pre_restore",
                label="清空重开前自动保护点",
                summary=current_st.get("detail") or "",
            )
        except OSError:
            safety_cp = None

    rollback_n = max(0, min(int(rollback_messages), 50))
    non_sys = [m for m in store.list_messages(room_id) if m["sender"] != "system"]
    if not non_sys:
        new_cursor = 0
    elif rollback_n == 0:
        new_cursor = int(non_sys[-1]["id"])
    elif rollback_n >= len(non_sys):
        new_cursor = 0
    else:
        # Setting cursor to the message just before the last `rollback_n` messages
        # delivers those `rollback_n` messages as fresh delta context.
        new_cursor = int(non_sys[-rollback_n - 1]["id"])

    bridge = ""
    if with_bridge:
        bridge = build_memory_bridge(
            store,
            room_id,
            agent_id,
            new_cursor,
            label="清空重开记忆桥接",
        )

    detail = (
        f"已重置为新会话（含记忆桥接，回看最近 {rollback_n} 条消息）"
        if with_bridge
        else f"已重置为全新空白会话（回看最近 {rollback_n} 条消息）"
    )
    updated_state = store.set_agent_state(
        room_id,
        agent_id,
        status="idle",
        detail=detail,
        session_id=None,
        cursor_msg_id=new_cursor,
        memory_bridge=bridge,
    )
    _sync_squad_session(room, agent_id, None, registry=registry)
    return {
        "state": updated_state,
        "safety_checkpoint": safety_cp,
        "cursor_msg_id": new_cursor,
        "with_bridge": with_bridge,
    }


def remove_checkpoint(store, checkpoint_id: str) -> dict[str, Any] | None:
    deleted = store.delete_checkpoint(checkpoint_id)
    if deleted:
        _remove_snapshot_dir(deleted.get("snapshot_path") or "")
    return deleted
