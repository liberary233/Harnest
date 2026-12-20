from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hub.config import AGENT_ORDER


@dataclass
class WorktreeInfo:
    agent_id: str
    branch: str
    path: Path
    changed_files: list[str]
    commits_ahead: int
    diff_stat: str
    diff_preview: str


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
    )


class WorktreeManager:
    """Manages isolated Git worktrees per AI agent inside <repo>/.harness-worktrees/<room_id>/<agent_id>."""

    def __init__(self, repo_path: str | Path, room_id: str) -> None:
        self.repo_path = Path(repo_path).resolve()
        self.room_id = room_id
        self.base_dir = self.repo_path / ".harness-worktrees" / room_id

    def is_git_repo(self) -> bool:
        res = _git(self.repo_path, "rev-parse", "--is-inside-work-tree", check=False)
        return res.returncode == 0 and res.stdout.strip() == "true"

    def base_branch(self) -> str:
        res = _git(self.repo_path, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        if res.returncode == 0 and res.stdout.strip() and res.stdout.strip() != "HEAD":
            return res.stdout.strip()
        return "main"

    def ensure_worktrees(self, agents: tuple[str, ...] = AGENT_ORDER) -> dict[str, tuple[str, Path]]:
        """Create one isolated branch + worktree per agent (idempotent)."""
        if not self.is_git_repo():
            raise RuntimeError(f"Not a git repository: {self.repo_path}")

        self.base_dir.mkdir(parents=True, exist_ok=True)
        # Ensure .harness-worktrees is ignored locally in .git/info/exclude so main stays clean
        exclude_file = self.repo_path / ".git" / "info" / "exclude"
        if exclude_file.exists():
            existing = exclude_file.read_text(encoding="utf-8")
            additions = [p for p in (".harness-worktrees/", ".collab/") if p not in existing]
            if additions:
                with exclude_file.open("a", encoding="utf-8") as fh:
                    fh.write("\n" + "\n".join(additions) + "\n")

        base = self.base_branch()
        created: dict[str, tuple[str, Path]] = {}
        for agent_id in agents:
            branch = f"agent/{self.room_id}/{agent_id}"
            wt_path = self.base_dir / agent_id
            if not wt_path.exists():
                branch_exists = (
                    _git(self.repo_path, "show-ref", "--verify", f"refs/heads/{branch}", check=False).returncode == 0
                )
                if branch_exists:
                    _git(self.repo_path, "worktree", "add", str(wt_path), branch)
                else:
                    _git(self.repo_path, "worktree", "add", "-b", branch, str(wt_path), base)
            created[agent_id] = (branch, wt_path)
        return created

    def inspect_worktree(self, agent_id: str, branch: str, wt_path: Path, max_diff_chars: int = 8000) -> WorktreeInfo:
        if not wt_path.exists():
            return WorktreeInfo(agent_id, branch, wt_path, [], 0, "", "")

        base = self.base_branch()
        status_out = _git(wt_path, "status", "--porcelain", check=False).stdout.strip()
        changed_files = [line.strip() for line in status_out.splitlines() if line.strip()]

        ahead_res = _git(wt_path, "rev-list", "--count", f"{base}..HEAD", check=False)
        commits_ahead = int(ahead_res.stdout.strip()) if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit() else 0

        # Show combined diff against base (both committed and uncommitted changes)
        diff_stat = _git(wt_path, "diff", "--stat", base, check=False).stdout.strip()
        diff_full = _git(wt_path, "diff", base, check=False).stdout

        # Also include untracked file previews if any
        untracked = _git(wt_path, "ls-files", "--others", "--exclude-standard", check=False).stdout.splitlines()
        untracked_notes = []
        for rel in untracked[:5]:
            p = wt_path / rel
            if p.is_file() and p.stat().st_size < 16_000:
                try:
                    snippet = p.read_text(encoding="utf-8", errors="replace")[:1200]
                    untracked_notes.append(f"+++ new file: {rel}\n{snippet}")
                except OSError:
                    pass
        if untracked_notes:
            diff_full = (diff_full + "\n" + "\n\n".join(untracked_notes)).strip()

        if len(diff_full) > max_diff_chars:
            diff_full = diff_full[:max_diff_chars] + "\n... [diff truncated]"

        return WorktreeInfo(
            agent_id=agent_id,
            branch=branch,
            path=wt_path,
            changed_files=changed_files,
            commits_ahead=commits_ahead,
            diff_stat=diff_stat,
            diff_preview=diff_full,
        )

    def snapshot_all(self, agent_states: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        ordered = [a for a in AGENT_ORDER if a in agent_states] + [
            a for a in agent_states if a not in AGENT_ORDER
        ]
        for agent_id in ordered:
            st = agent_states.get(agent_id) or {}
            wt = st.get("worktree_path")
            br = st.get("branch")
            if not wt or not br:
                continue
            info = self.inspect_worktree(agent_id, br, Path(wt))
            results.append(
                {
                    "agent_id": info.agent_id,
                    "branch": info.branch,
                    "path": str(info.path),
                    "changed_files": info.changed_files,
                    "commits_ahead": info.commits_ahead,
                    "diff_stat": info.diff_stat,
                    "diff_preview": info.diff_preview,
                }
            )
        return results
