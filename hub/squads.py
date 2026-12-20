from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from hub.config import DATA_DIR

SQUADS_DIR = DATA_DIR / "squads"


class SquadRegistry:
    """Persists named multi-AI execution groups (existing session bindings, models, cost guardrails)."""

    def __init__(self, squads_dir: Path = SQUADS_DIR) -> None:
        self.squads_dir = squads_dir
        self.squads_dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, squad_id: str) -> Path:
        safe = "".join(c for c in squad_id if c.isalnum() or c in ("-", "_"))
        if not safe:
            raise ValueError(f"Invalid squad_id: {squad_id}")
        return self.squads_dir / f"{safe}.json"

    def save(self, squad: dict[str, Any]) -> Path:
        squad["updated_at"] = time.time()
        p = self.path_for(squad["id"])
        p.write_text(json.dumps(squad, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def load(self, squad_id: str) -> dict[str, Any]:
        p = self.path_for(squad_id)
        if not p.exists():
            raise FileNotFoundError(f"Squad `{squad_id}` not found at {p}")
        return json.loads(p.read_text(encoding="utf-8"))

    def list_all(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.squads_dir.glob("*.json")):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                continue
        return out
