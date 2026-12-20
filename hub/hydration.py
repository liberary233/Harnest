from __future__ import annotations

import json
from pathlib import Path

AGY_BRAIN_ROOT = Path.home() / ".gemini" / "antigravity" / "brain"


def extract_agy_desktop_digest(conversation_id: str, max_chars: int = 4200, recent_pairs: int = 6) -> str:
    """
    Build a concise, high-signal memory bridge from an Antigravity Desktop conversation
    so an `agy` CLI session inherits its full context and artifact pointers cleanly.
    """
    brain_dir = AGY_BRAIN_ROOT / conversation_id
    if not brain_dir.exists():
        return f"(Antigravity Desktop conversation `{conversation_id}` directory not found.)"

    lines: list[str] = [
        f"### Memory Bridge from Antigravity Desktop Conversation `{conversation_id}`",
        f"- Brain directory (readable on disk): `{brain_dir}`",
    ]

    # List notable user-facing markdown artifacts in the brain directory
    artifacts = [
        p for p in sorted(brain_dir.glob("*.md"))
        if not p.name.endswith(".metadata.json")
    ]
    if artifacts:
        lines.append("- Key artifacts you authored in that conversation:")
        for art in artifacts[:8]:
            lines.append(f"  - `{art}` ({art.stat().st_size} bytes)")

    transcript_path = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
    if transcript_path.exists():
        raw_lines = transcript_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        extracted: list[tuple[str, str]] = []
        for raw in raw_lines[-300:]:
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            role = str(obj.get("type") or obj.get("role") or "")
            if role not in ("USER_INPUT", "PLANNER_RESPONSE", "user", "assistant"):
                continue
            txt = obj.get("text") or obj.get("content") or obj.get("message") or ""
            if isinstance(txt, list):
                txt = " ".join(str(x.get("text", "")) for x in txt if isinstance(x, dict))
            if not isinstance(txt, str):
                continue
            cleaned = txt.strip()
            if not cleaned:
                continue
            # Strip XML wrapper tags on USER_INPUT for readability
            cleaned = cleaned.replace("<USER_REQUEST>", "").replace("</USER_REQUEST>", "").strip()
            label = "User" if "USER" in role.upper() else "Gemini (your prior self)"
            extracted.append((label, cleaned[:650]))

        if extracted:
            lines.append(f"- Most recent {min(len(extracted), recent_pairs * 2)} dialogue turns:")
            for label, snippet in extracted[-(recent_pairs * 2):]:
                lines.append(f"  - **{label}**: {snippet}")

    digest = "\n".join(lines)
    if len(digest) > max_chars:
        digest = digest[:max_chars] + "\n... [digest truncated; read full artifacts on disk if needed]"
    return digest


def extract_workspace_brief(workspace: str | Path, max_chars: int = 3500) -> str:
    """
    Create a compact executive brief of key workspace docs (AGENTS.md, CODEX_EXECUTION_PLAN.md headings,
    .codex_handoff.md) so a newly joined agent (like Claude Opus 5.5) gets instant context at minimal token cost.
    """
    root = Path(workspace)
    if not root.exists():
        return ""

    parts: list[str] = [f"### Workspace Executive Brief (`{root}`)"]

    agents_md = root / "AGENTS.md"
    if agents_md.exists():
        txt = agents_md.read_text(encoding="utf-8", errors="ignore").strip()
        parts.append("#### AGENTS.md (latest progress excerpt):\n" + txt[:1800])

    plan_md = root / "CODEX_EXECUTION_PLAN.md"
    if plan_md.exists():
        txt = plan_md.read_text(encoding="utf-8", errors="ignore")
        headings = [l.strip() for l in txt.splitlines() if l.startswith("#")]
        parts.append(
            f"#### CODEX_EXECUTION_PLAN.md (`{plan_md}`, {len(txt)} chars) — Sections:\n"
            + "\n".join(f"- {h}" for h in headings[:18])
        )

    stage1_report = root / "LoopMLA-DSA" / "STAGE1_REPORT.md"
    if stage1_report.exists():
        parts.append(f"- Latest report available to inspect on disk: `{stage1_report}`")

    brief = "\n\n".join(parts)
    if len(brief) > max_chars:
        brief = brief[:max_chars] + "\n... [brief truncated; inspect files directly as needed]"
    return brief
