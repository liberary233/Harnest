"""Shared Documents & Cross-AI Skill Library helpers.

Supports the Agent Skills (SKILL.md) progressive-disclosure format:
- YAML frontmatter (`name`, `description`) + Markdown body
- Materialized on disk so Claude / Codex / Antigravity CLIs can read directly by path
- Local skill discovery across ~/.claude/skills, ~/.codex/skills, ~/.gemini/antigravity/skills, ~/.agents/skills
"""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import Any


VALID_SCOPES = ("global", "room")
VALID_MODES = ("skill", "always", "manual")

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)


def slugify(text: str, fallback: str = "doc") -> str:
    raw = (text or "").strip().lower()
    # Keep ASCII alnum, CJK chars, dashes and underscores
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", raw).strip("-_")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > 48:
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
        cleaned = f"{cleaned[:40].rstrip('-_')}-{digest}"
    return cleaned


def _yaml_quote(value: str) -> str:
    v = (value or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").strip()
    return f'"{v}"'


def render_skill_markdown(name: str, description: str, content: str) -> str:
    body = (content or "").lstrip("\n")
    # If content already starts with frontmatter, strip it before re-wrapping
    m = _FRONTMATTER_RE.match(body)
    if m:
        body = m.group(2).lstrip("\n")
    header = (
        "---\n"
        f"name: {_yaml_quote(name)}\n"
        f"description: {_yaml_quote(description)}\n"
        "---\n\n"
    )
    return header + body + ("" if body.endswith("\n") or not body else "\n")


def parse_skill_markdown(raw: str, fallback_name: str = "untitled") -> tuple[str, str, str]:
    """Return (name, description, body) from a SKILL.md or plain markdown file."""
    text = (raw or "").lstrip("\ufeff")
    m = _FRONTMATTER_RE.match(text)
    name = fallback_name
    desc = ""
    body = text
    if m:
        fm_text, body = m.group(1), m.group(2).lstrip("\n")
        for line in fm_text.splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            key = k.strip().lower()
            val = v.strip()
            if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
                val = val[1:-1]
            if key == "name" and val:
                name = val
            elif key == "description" and val:
                desc = val
    if not desc:
        for line in body.splitlines():
            s = line.strip().lstrip("#").strip()
            if s:
                desc = s[:140]
                break
    return name, desc, body


def doc_disk_path(data_dir: Path, *, scope: str, slug: str, room_id: str = "") -> Path:
    if scope == "global":
        return data_dir / "shared_skills" / slug / "SKILL.md"
    safe_room = re.sub(r"[^a-zA-Z0-9_-]+", "_", room_id or "default")
    return data_dir / "rooms" / safe_room / "docs" / f"{slug}.md"


def sync_doc_file(data_dir: Path, doc: dict[str, Any]) -> str:
    path = doc_disk_path(
        data_dir,
        scope=doc["scope"],
        slug=doc["slug"],
        room_id=doc.get("room_id") or "",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = render_skill_markdown(doc["name"], doc.get("description") or "", doc.get("content") or "")
    path.write_text(rendered, encoding="utf-8")
    return str(path.resolve())


def remove_doc_file(data_dir: Path, doc: dict[str, Any]) -> None:
    path = doc_disk_path(
        data_dir,
        scope=doc["scope"],
        slug=doc["slug"],
        room_id=doc.get("room_id") or "",
    )
    try:
        if doc["scope"] == "global":
            if path.parent.exists() and path.parent.name == doc["slug"]:
                shutil.rmtree(path.parent, ignore_errors=True)
        elif path.exists():
            path.unlink()
    except OSError:
        pass


def discover_local_skills() -> list[dict[str, Any]]:
    """Scan local AI CLI skill directories for importable SKILL.md files."""
    home = Path.home()
    roots: list[tuple[str, str, Path]] = [
        ("claude", "Claude", home / ".claude" / "skills"),
        ("gpt", "Codex", home / ".codex" / "skills"),
        ("gemini", "Antigravity", home / ".gemini" / "antigravity" / "skills"),
        ("agents", "通用 (.agents)", home / ".agents" / "skills"),
    ]
    results: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for source_id, source_label, root in roots:
        if not root.is_dir():
            continue
        try:
            candidates = sorted(root.glob("*/SKILL.md"))
        except OSError:
            continue
        for skill_file in candidates:
            try:
                resolved = str(skill_file.resolve())
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                raw = skill_file.read_text(encoding="utf-8", errors="replace")
                name, desc, body = parse_skill_markdown(raw, fallback_name=skill_file.parent.name)
                results.append(
                    {
                        "id": hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:12],
                        "source_agent": source_id,
                        "source_label": source_label,
                        "slug": slugify(skill_file.parent.name),
                        "name": name,
                        "description": desc,
                        "path": resolved,
                        "size_bytes": len(raw.encode("utf-8")),
                        "content": body,
                    }
                )
            except OSError:
                continue
    return results
