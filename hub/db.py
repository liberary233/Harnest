from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from hub.errors import system_message
from hub.progress import worklog
from hub.squads import SquadRegistry
from hub.config import AGENTS, AGENT_ORDER, DATA_DIR, DB_PATH


def _now() -> float:
    return time.time()


ANNOUNCEMENT_LIMIT = 600


class AnnouncementConflict(Exception):
    """Another client changed the announcement while this one was editing."""


class Store:
    """SQLite (WAL mode) persistence for rooms, group messages, live activities, agent states/configs, tasks, and file leases."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rooms (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    mode TEXT NOT NULL,              -- 'discuss' | 'dev' | 'squad'
                    topic TEXT NOT NULL,
                    repo_path TEXT,
                    squad_id TEXT,
                    status TEXT NOT NULL,            -- 'running' | 'consensus' | 'done' | 'paused' | 'failed'
                    max_turns INTEGER NOT NULL DEFAULT 12,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    sender TEXT NOT NULL,
                    content TEXT NOT NULL,
                    mentions TEXT NOT NULL DEFAULT '[]',
                    tags TEXT NOT NULL DEFAULT '[]',
                    elapsed_s REAL,
                    session_id TEXT,
                    meta TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pinned_rooms (
                    room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE,
                    pinned_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS announcements (
                    room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE,
                    text TEXT,
                    revision INTEGER NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    agent_id TEXT NOT NULL,
                    kind TEXT NOT NULL,              -- 'command' | 'tool' | 'file' | 'thought' | 'progress' | 'system'
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'running', -- 'running' | 'done' | 'error'
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_states (
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    agent_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    session_id TEXT,
                    cursor_msg_id INTEGER NOT NULL DEFAULT 0,
                    branch TEXT,
                    worktree_path TEXT,
                    memory_bridge TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (room_id, agent_id)
                );

                CREATE TABLE IF NOT EXISTS agent_configs (
                    agent_id TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    effort TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS room_agent_configs (
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    agent_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    effort TEXT NOT NULL,
                    standby INTEGER NOT NULL DEFAULT 0,
                    on_demand INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (room_id, agent_id)
                );

                CREATE TABLE IF NOT EXISTS room_roles (
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    agent_id TEXT NOT NULL, role TEXT NOT NULL, prompt TEXT NOT NULL,
                    notes TEXT NOT NULL, revision INTEGER NOT NULL,
                    PRIMARY KEY(room_id, agent_id)
                );

                CREATE TABLE IF NOT EXISTS job_watches (
                    room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE,
                    token TEXT UNIQUE NOT NULL, host TEXT NOT NULL, agent TEXT NOT NULL,
                    phase TEXT NOT NULL, note TEXT NOT NULL, created REAL NOT NULL,
                    next_check REAL NOT NULL, revision INTEGER DEFAULT 0,
                    allow_edits INTEGER NOT NULL, policy TEXT NOT NULL,
                    remaining INTEGER NOT NULL, claude_left INTEGER,
                    log_offset INTEGER NOT NULL DEFAULT 0,
                    last_log_size INTEGER NOT NULL DEFAULT 0,
                    last_log_change REAL NOT NULL DEFAULT 0,
                    event_offset INTEGER NOT NULL DEFAULT 0,
                    stall_after INTEGER NOT NULL DEFAULT 900,
                    expected_after INTEGER NOT NULL DEFAULT 0,
                    alert_cooldown REAL NOT NULL DEFAULT 0,
                    checkup_count INTEGER NOT NULL DEFAULT 0,
                    vanish_strikes INTEGER NOT NULL DEFAULT 0,
                    last_tail TEXT NOT NULL DEFAULT '',
                    last_event TEXT NOT NULL DEFAULT '',
                    wake_mode TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    owner TEXT,
                    status TEXT NOT NULL,
                    reviewer TEXT,
                    notes TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS file_leases (
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    file_path TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    acquired_at REAL NOT NULL,
                    PRIMARY KEY (room_id, file_path)
                );

                CREATE TABLE IF NOT EXISTS memory_checkpoints (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    agent_id TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'auto',
                    pinned INTEGER NOT NULL DEFAULT 0,
                    label TEXT NOT NULL DEFAULT '',
                    session_id TEXT,
                    cursor_msg_id INTEGER NOT NULL DEFAULT 0,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    model TEXT NOT NULL DEFAULT '',
                    effort TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    snapshot_kind TEXT NOT NULL DEFAULT 'none',
                    snapshot_path TEXT NOT NULL DEFAULT '',
                    source_path TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT '',
                    parent_id TEXT,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_mem_cp_room_agent
                    ON memory_checkpoints(room_id, agent_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS custom_agents (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    auth_mode TEXT NOT NULL DEFAULT '自定义',
                    role TEXT NOT NULL DEFAULT '自定义协作角色',
                    accent TEXT NOT NULL DEFAULT '#64748b',
                    binary TEXT NOT NULL,
                    acp_args TEXT NOT NULL DEFAULT '[]',
                    acp_edit_args TEXT NOT NULL DEFAULT '[]',
                    aliases TEXT NOT NULL DEFAULT '[]',
                    default_model TEXT NOT NULL DEFAULT 'default',
                    system_prompt_hint TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    install_cmd TEXT NOT NULL DEFAULT '',
                    auth_cmd TEXT NOT NULL DEFAULT '',
                    docs_url TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_preferences (
                    agent_id TEXT PRIMARY KEY,
                    enabled INTEGER,
                    custom_binary TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS shared_docs (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL DEFAULT 'room',
                    room_id TEXT NOT NULL DEFAULT '',
                    slug TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'skill',
                    content TEXT NOT NULL DEFAULT '',
                    source_agent TEXT NOT NULL DEFAULT '',
                    source_path TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 1,
                    updated_by TEXT NOT NULL DEFAULT 'human',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_shared_docs_scope_room
                    ON shared_docs(scope, room_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS shared_doc_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT 'human',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_shared_doc_versions_doc
                    ON shared_doc_versions(doc_id, revision DESC);
                """
            )
            # Migrate existing DBs smoothly if squad_id column is missing
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(rooms)").fetchall()}
            if "squad_id" not in cols:
                conn.execute("ALTER TABLE rooms ADD COLUMN squad_id TEXT")

            acols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_states)").fetchall()}
            if "memory_bridge" not in acols:
                conn.execute("ALTER TABLE agent_states ADD COLUMN memory_bridge TEXT NOT NULL DEFAULT ''")

            rcols = {r["name"] for r in conn.execute("PRAGMA table_info(room_agent_configs)").fetchall()}
            if "on_demand" not in rcols:
                conn.execute("ALTER TABLE room_agent_configs ADD COLUMN on_demand INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE room_agent_configs SET on_demand=1 WHERE agent_id='claude'")

            # Migrate existing job_watches table smoothly for event-driven monitoring columns
            wcols = {r["name"] for r in conn.execute("PRAGMA table_info(job_watches)").fetchall()}
            watch_migrations = (
                ("log_offset", "INTEGER NOT NULL DEFAULT 0"),
                ("last_log_size", "INTEGER NOT NULL DEFAULT 0"),
                ("last_log_change", "REAL NOT NULL DEFAULT 0"),
                ("event_offset", "INTEGER NOT NULL DEFAULT 0"),
                ("stall_after", "INTEGER NOT NULL DEFAULT 900"),
                ("expected_after", "INTEGER NOT NULL DEFAULT 0"),
                ("alert_cooldown", "REAL NOT NULL DEFAULT 0"),
                ("checkup_count", "INTEGER NOT NULL DEFAULT 0"),
                ("vanish_strikes", "INTEGER NOT NULL DEFAULT 0"),
                ("last_tail", "TEXT NOT NULL DEFAULT ''"),
                ("last_event", "TEXT NOT NULL DEFAULT ''"),
                ("wake_mode", "TEXT NOT NULL DEFAULT ''"),
                ("label", "TEXT NOT NULL DEFAULT ''"),
            )
            for col_name, col_def in watch_migrations:
                if col_name not in wcols:
                    conn.execute(f"ALTER TABLE job_watches ADD COLUMN {col_name} {col_def}")

            # Seed default runtime model/effort settings if absent
            now = _now()
            for aid in AGENT_ORDER:
                prof = AGENTS[aid]
                conn.execute(
                    """
                    INSERT OR IGNORE INTO agent_configs (agent_id, model, effort, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (aid, prof.default_model, prof.default_effort, now),
                )

            # Backfill rooms created before room settings were introduced.
            for room in conn.execute("""
                SELECT id, squad_id FROM rooms WHERE NOT EXISTS
                (SELECT 1 FROM room_agent_configs WHERE room_id = rooms.id)
            """).fetchall():
                self._seed_room_configs(conn, room["id"], room["squad_id"])

    @staticmethod
    def _seed_room_configs(conn: sqlite3.Connection, room_id: str, squad_id: str | None) -> None:
        # Snapshot the effective defaults once. Older squads only used role_mode for standby.
        conn.execute("""
            INSERT INTO room_agent_configs (room_id, agent_id, model, effort, on_demand)
            SELECT ?, agent_id, model, effort, CASE WHEN agent_id='claude' THEN 1 ELSE 0 END FROM agent_configs
        """, (room_id,))
        if squad_id:
            try:
                members = SquadRegistry().load(squad_id).get("agents", {})
            except (OSError, ValueError):
                return
            for aid, member in members.items():
                if member.get("role_mode") == "standby":
                    conn.execute("UPDATE room_agent_configs SET standby=1 WHERE room_id=? AND agent_id=?",
                                 (room_id, aid))

    def room_configs(self, room_id: str) -> dict[str, dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT c.*, r.role, r.prompt AS role_prompt, r.notes AS role_notes,
                       COALESCE(r.revision, 0) AS role_revision
                FROM room_agent_configs c LEFT JOIN room_roles r USING(room_id, agent_id)
                WHERE c.room_id=?
            """, (room_id,))
            return {
                r["agent_id"]: dict(r, standby=bool(r["standby"]), on_demand=bool(r["on_demand"]))
                for r in rows
            }

    def save_role(self, room_id, agent_id, role, prompt, notes, revision):
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT revision FROM room_roles WHERE room_id=? AND agent_id=?",
                                   (room_id, agent_id)).fetchone()
            if (current["revision"] if current else 0) != revision:
                return False
            conn.execute("""INSERT OR REPLACE INTO room_roles(room_id,agent_id,role,prompt,notes,revision)
                            VALUES(?,?,?,?,?,?)""", (room_id, agent_id, role, prompt, notes, revision + 1))
            return True

    def list_custom_agents(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM custom_agents ORDER BY created_at ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            for field in ("acp_args", "acp_edit_args", "aliases"):
                try:
                    d[field] = json.loads(d[field] or "[]")
                except json.JSONDecodeError:
                    d[field] = []
            out.append(d)
        return out

    def upsert_custom_agent(
        self,
        *,
        agent_id: str,
        name: str,
        binary: str,
        acp_args: list[str] | None = None,
        acp_edit_args: list[str] | None = None,
        role: str = "自定义协作角色",
        accent: str = "#64748b",
        auth_mode: str = "自定义",
        harness: str = "",
        aliases: list[str] | None = None,
        default_model: str = "default",
        system_prompt_hint: str = "",
        description: str = "",
        install_cmd: str = "",
        auth_cmd: str = "",
        docs_url: str = "",
    ) -> dict[str, Any]:
        now = _now()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO custom_agents (
                    id, name, harness, auth_mode, role, accent, binary,
                    acp_args, acp_edit_args, aliases, default_model,
                    system_prompt_hint, description, install_cmd, auth_cmd, docs_url,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    harness=excluded.harness,
                    auth_mode=excluded.auth_mode,
                    role=excluded.role,
                    accent=excluded.accent,
                    binary=excluded.binary,
                    acp_args=excluded.acp_args,
                    acp_edit_args=excluded.acp_edit_args,
                    aliases=excluded.aliases,
                    default_model=excluded.default_model,
                    system_prompt_hint=excluded.system_prompt_hint,
                    description=excluded.description,
                    install_cmd=excluded.install_cmd,
                    auth_cmd=excluded.auth_cmd,
                    docs_url=excluded.docs_url,
                    updated_at=excluded.updated_at
                """,
                (
                    agent_id,
                    name,
                    harness or f"{name} (ACP)",
                    auth_mode or "自定义",
                    role or "自定义协作角色",
                    accent or "#64748b",
                    binary,
                    json.dumps(acp_args or ["acp"], ensure_ascii=False),
                    json.dumps(acp_edit_args or [], ensure_ascii=False),
                    json.dumps(aliases or [agent_id], ensure_ascii=False),
                    default_model or "default",
                    system_prompt_hint,
                    description,
                    install_cmd,
                    auth_cmd,
                    docs_url,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO agent_configs (agent_id, model, effort, updated_at)
                VALUES (?, ?, 'default', ?)
                """,
                (agent_id, default_model or "default", now),
            )
        return next(a for a in self.list_custom_agents() if a["id"] == agent_id)

    def delete_custom_agent(self, agent_id: str) -> bool:
        with self._conn() as conn:
            res = conn.execute("DELETE FROM custom_agents WHERE id = ?", (agent_id,))
            conn.execute("DELETE FROM agent_preferences WHERE agent_id = ?", (agent_id,))
            conn.execute("DELETE FROM agent_configs WHERE agent_id = ?", (agent_id,))
            return bool(res.rowcount)

    def get_agent_preferences(self) -> dict[str, dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM agent_preferences").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            d["enabled"] = None if d["enabled"] is None else bool(d["enabled"])
            out[d["agent_id"]] = d
        return out

    def set_agent_preference(
        self,
        agent_id: str,
        *,
        enabled: bool | None = None,
        custom_binary: str | None = None,
    ) -> dict[str, Any]:
        now = _now()
        existing = self.get_agent_preferences().get(agent_id) or {"enabled": None, "custom_binary": ""}
        new_enabled = existing["enabled"] if enabled is None else bool(enabled)
        new_bin = existing["custom_binary"] if custom_binary is None else custom_binary.strip()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO agent_preferences (agent_id, enabled, custom_binary, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    enabled=excluded.enabled,
                    custom_binary=excluded.custom_binary,
                    updated_at=excluded.updated_at
                """,
                (agent_id, None if new_enabled is None else int(new_enabled), new_bin, now),
            )
        return {"agent_id": agent_id, "enabled": new_enabled, "custom_binary": new_bin, "updated_at": now}

    def patch_room_config(self, room_id: str, agent_id: str, *, model: str | None = None,
                          effort: str | None = None, standby: bool | None = None,
                          on_demand: bool | None = None) -> None:
        from hub import registry

        profile = registry.get_profile(agent_id, self)
        if not profile:
            raise ValueError("未知成员")
        if model is not None and profile.model_options and model not in {m.id for m in profile.model_options}:
            raise ValueError("不支持的模型")
        if effort is not None and profile.effort_options and effort not in profile.effort_options:
            raise ValueError("不支持的思考强度")
        with self._conn() as conn:
            result = conn.execute("""
                UPDATE room_agent_configs SET model=COALESCE(?, model), effort=COALESCE(?, effort),
                    standby=COALESCE(?, standby), on_demand=COALESCE(?, on_demand)
                WHERE room_id=? AND agent_id=?
            """, (
                model,
                effort,
                None if standby is None else int(standby),
                None if on_demand is None else int(on_demand),
                room_id,
                agent_id,
            ))
            if not result.rowcount:
                raise KeyError(room_id)

    def ensure_room_agent(self, room_id: str, agent_id: str, *, standby: bool = False,
                          on_demand: bool | None = None) -> None:
        from hub import registry

        prof = registry.get_profile(agent_id, self)
        if not prof:
            raise ValueError(f"未知成员: {agent_id}")
        cfgs = self.get_agent_configs()
        cfg = cfgs.get(agent_id) or {"model": prof.default_model, "effort": prof.default_effort}
        od = (agent_id == "claude") if on_demand is None else bool(on_demand)
        now = _now()
        with self._conn() as conn:
            if not conn.execute("SELECT 1 FROM rooms WHERE id=?", (room_id,)).fetchone():
                raise KeyError(room_id)
            conn.execute(
                """
                INSERT OR IGNORE INTO room_agent_configs (room_id, agent_id, model, effort, standby, on_demand)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (room_id, agent_id, cfg["model"], cfg["effort"], int(standby), int(od)),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO agent_states (room_id, agent_id, status, detail, session_id, cursor_msg_id, updated_at)
                VALUES (?, ?, 'idle', '待命中', NULL, 0, ?)
                """,
                (room_id, agent_id, now),
            )

    def remove_room_agent(self, room_id: str, agent_id: str) -> None:
        with self._conn() as conn:
            if not conn.execute("SELECT 1 FROM rooms WHERE id=?", (room_id,)).fetchone():
                raise KeyError(room_id)
            rows = conn.execute(
                "SELECT agent_id FROM room_agent_configs WHERE room_id=?",
                (room_id,),
            ).fetchall()
            members = [r["agent_id"] for r in rows]
            if agent_id not in members:
                raise KeyError(agent_id)
            if len(members) <= 1:
                raise ValueError("房间至少需要保留 1 位成员")
            conn.execute("DELETE FROM room_agent_configs WHERE room_id=? AND agent_id=?", (room_id, agent_id))
            conn.execute("DELETE FROM room_roles WHERE room_id=? AND agent_id=?", (room_id, agent_id))

    def get_agent_configs(self) -> dict[str, dict[str, Any]]:
        from hub import registry

        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM agent_configs").fetchall()
        out = {r["agent_id"]: dict(r) for r in rows}
        profiles, order = registry.all_profiles(self)
        for aid in order:
            if aid not in out:
                prof = profiles[aid]
                out[aid] = {"agent_id": aid, "model": prof.default_model, "effort": prof.default_effort}
        return out

    def set_agent_config(self, agent_id: str, *, model: str | None = None, effort: str | None = None) -> dict[str, Any]:
        from hub import registry

        if not registry.get_profile(agent_id, self):
            raise ValueError(f"Unknown agent_id: {agent_id}")
        cur = self.get_agent_configs()[agent_id]
        new_model = model.strip() if model else cur["model"]
        new_effort = effort.strip() if effort else cur["effort"]
        now = _now()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO agent_configs (agent_id, model, effort, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    model=excluded.model,
                    effort=excluded.effort,
                    updated_at=excluded.updated_at
                """,
                (agent_id, new_model, new_effort, now),
            )
            row = conn.execute("SELECT * FROM agent_configs WHERE agent_id = ?", (agent_id,)).fetchone()
        return dict(row)

    def create_room(
        self,
        title: str,
        mode: str,
        topic: str,
        repo_path: str | None = None,
        squad_id: str | None = None,
        max_turns: int = 12,
        *,
        agent_ids: list[str] | None = None,
        standby_agents: list[str] | None = None,
        on_demand_agents: list[str] | None = None,
        initial_status: str = "running",
    ) -> dict[str, Any]:
        from hub import registry

        room_id = f"room-{uuid.uuid4().hex[:8]}"
        now = _now()
        profiles, _ = registry.all_profiles(self)
        chosen_ids = (
            [aid for aid in agent_ids if aid in profiles]
            if agent_ids is not None
            else list(AGENT_ORDER)
        )
        if not chosen_ids:
            chosen_ids = list(AGENT_ORDER)
        standby_set = set(standby_agents or [])
        on_demand_set = {"claude"} if on_demand_agents is None else set(on_demand_agents)
        global_cfgs = self.get_agent_configs()

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO rooms (id, title, mode, topic, repo_path, squad_id, status, max_turns, turn_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (room_id, title, mode, topic, repo_path, squad_id, initial_status, max_turns, now, now),
            )
            if agent_ids is None:
                self._seed_room_configs(conn, room_id, squad_id)
            else:
                for aid in chosen_ids:
                    prof = profiles[aid]
                    cfg = global_cfgs.get(aid) or {"model": prof.default_model, "effort": prof.default_effort}
                    conn.execute(
                        """
                        INSERT INTO room_agent_configs (room_id, agent_id, model, effort, standby, on_demand)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (room_id, aid, cfg["model"], cfg["effort"], int(aid in standby_set), int(aid in on_demand_set)),
                    )
            for agent_id in chosen_ids:
                conn.execute(
                    """
                    INSERT INTO agent_states (room_id, agent_id, status, detail, session_id, cursor_msg_id, updated_at)
                    VALUES (?, ?, 'idle', '待命中', NULL, 0, ?)
                    """,
                    (room_id, agent_id, now),
                )
        return self.get_room(room_id)  # type: ignore[return-value]

    def update_room(self, room_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [room_id]
        with self._conn() as conn:
            conn.execute(f"UPDATE rooms SET {cols} WHERE id = ?", vals)

    _WATCH_UPDATABLE = frozenset({
        "log_offset", "last_log_size", "last_log_change", "event_offset",
        "stall_after", "expected_after", "alert_cooldown", "checkup_count",
        "vanish_strikes", "last_tail", "last_event", "wake_mode", "label",
        "remaining", "claude_left",
    })

    def add_watch(
        self,
        room_id,
        token,
        host,
        agent,
        allow_edits,
        policy,
        remaining,
        claude_left,
        *,
        stall_after: int = 900,
        expected_after: int = 0,
        label: str = "",
    ):
        now = _now()
        with self._conn() as conn:
            conn.execute("DELETE FROM job_watches WHERE room_id=?", (room_id,))
            conn.execute("""
                INSERT INTO job_watches(room_id,token,host,agent,phase,note,created,next_check,
                                        allow_edits,policy,remaining,claude_left,
                                        last_log_change,stall_after,expected_after,label)
                VALUES(?,?,?,?,'waiting','等待首次检查',?,?,?,?,?,?,?,?,?,?)
            """, (
                room_id, token, host, agent, now, now, allow_edits, policy, remaining, claude_left,
                now, max(0, int(stall_after)), max(0, int(expected_after)), (label or "")[:120],
            ))
            conn.execute("UPDATE rooms SET status='waiting' WHERE id=?", (room_id,))

    def get_watch(self, room_id):
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM job_watches WHERE room_id=?", (room_id,)).fetchone()
            return dict(row) if row else None

    def has_waiting_jobs(self):
        with self._conn() as conn:
            return bool(conn.execute("SELECT 1 FROM job_watches WHERE phase='waiting' LIMIT 1").fetchone())

    def due_watches(self):
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM job_watches WHERE phase='waiting' AND next_check<=?", (_now(),))]

    def change_watch(self, job, phase, note, delay=0, **fields):
        extra_keys = [k for k in fields if k in self._WATCH_UPDATABLE]
        with self._conn() as conn:
            params = (job["room_id"], job["token"], job["revision"])
            where = " WHERE room_id=? AND token=? AND revision=?"
            if phase == "cancel":
                changed = conn.execute("DELETE FROM job_watches" + where, params)
            else:
                sets = ["phase=?", "note=?", "next_check=?", "revision=revision+1"]
                vals = [phase, note, _now() + delay]
                for key in extra_keys:
                    sets.append(f"{key}=?")
                    vals.append(fields[key])
                changed = conn.execute(
                    f"UPDATE job_watches SET {', '.join(sets)}" + where,
                    (*vals, *params),
                )
            if not changed.rowcount:
                return False
            status = {"claimed": "running", "cancel": "paused"}.get(phase, phase)
            conn.execute("UPDATE rooms SET status=? WHERE id=?", (status, job["room_id"]))
            return True

    def rearm_watch(
        self,
        room_id: str,
        token: str,
        *,
        note: str = "体检通过，继续监控",
        delay: int = 15,
        remaining: int | None = None,
        claude_left: int | None = None,
        stall_after: int | None = None,
        expected_after: int | None = None,
        cooldown: int = 180,
    ) -> bool:
        now = _now()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM job_watches WHERE room_id=? AND token=? AND phase IN ('claimed', 'waiting', 'paused')",
                (room_id, token),
            ).fetchone()
            if not row:
                return False
            sets = [
                "phase='waiting'",
                "wake_mode=''",
                "note=?",
                "next_check=?",
                "last_log_change=?",
                "alert_cooldown=?",
                "vanish_strikes=0",
                "revision=revision+1",
            ]
            vals: list[Any] = [note, now + max(1, int(delay)), now, now + max(0, int(cooldown))]
            if remaining is not None:
                sets.append("remaining=?")
                vals.append(max(0, int(remaining)))
            if claude_left is not None:
                sets.append("claude_left=?")
                vals.append(max(0, int(claude_left)))
            if stall_after is not None:
                sets.append("stall_after=?")
                vals.append(max(0, int(stall_after)))
            if expected_after is not None:
                sets.append("expected_after=?")
                vals.append(max(0, int(expected_after)))
            elif row["last_event"] == "slow":
                # SLA checkup already acknowledged without extending expected_after; avoid repeating every cooldown.
                sets.append("expected_after=0")
            changed = conn.execute(
                f"UPDATE job_watches SET {', '.join(sets)} WHERE room_id=? AND token=? AND revision=?",
                (*vals, room_id, token, row["revision"]),
            )
            if not changed.rowcount:
                return False
            conn.execute("UPDATE rooms SET status='waiting' WHERE id=?", (room_id,))
            return True

    def watch_action(self, room_id, token, phase, note):
        job = self.get_watch(room_id)
        return bool(job and job["token"] == token and self.change_watch(job, phase, note))

    def finish_watch(self, token):
        with self._conn() as conn:
            conn.execute("DELETE FROM job_watches WHERE token=? AND phase='claimed'", (token,))

    def recover_watches(self):
        # Never replay a possibly already executed model turn after a crash.
        with self._conn() as conn:
            conn.execute("""UPDATE rooms SET status='paused' WHERE id IN
                          (SELECT room_id FROM job_watches WHERE phase='claimed')""")
            conn.execute("""UPDATE job_watches SET phase='paused', revision=revision+1,
                          note='唤醒时服务重启，请确认上次执行结果' WHERE phase='claimed'""")

    def pin_room(self, room_id: str, pinned: bool) -> None:
        with self._conn() as conn:
            if pinned:
                conn.execute("INSERT OR IGNORE INTO pinned_rooms VALUES (?, ?)", (room_id, _now()))
            else:
                conn.execute("DELETE FROM pinned_rooms WHERE room_id = ?", (room_id,))

    def list_rooms(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT r.*, p.pinned_at FROM rooms r LEFT JOIN pinned_rooms p ON p.room_id = r.id
                   ORDER BY p.pinned_at DESC, r.updated_at DESC LIMIT ?""", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_room(self, room_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            return dict(row) if row else None

    def add_message(
        self,
        room_id: str,
        sender: str,
        content: str,
        mentions: list[str] | None = None,
        tags: list[str] | None = None,
        elapsed_s: float | None = None,
        session_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _now()
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO messages (room_id, sender, content, mentions, tags, elapsed_s, session_id, meta, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    room_id,
                    sender,
                    content,
                    json.dumps(mentions or [], ensure_ascii=False),
                    json.dumps(tags or [], ensure_ascii=False),
                    elapsed_s,
                    session_id,
                    json.dumps(meta or {}, ensure_ascii=False),
                    now,
                ),
            )
            msg_id = cur.lastrowid
            conn.execute("UPDATE rooms SET updated_at = ? WHERE id = ?", (now, room_id))
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        return self._decode_message(dict(row))

    def get_announcement(self, room_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT text, revision, updated_at FROM announcements WHERE room_id = ?", (room_id,)
            ).fetchone()
        return dict(row) if row else {"text": None, "revision": 0, "updated_at": None}

    def set_announcement(self, room_id: str, text: str | None, revision: int) -> dict[str, Any]:
        if text is not None:
            text = text.strip()
            if not text or len(text) > ANNOUNCEMENT_LIMIT:
                raise ValueError(f"公告需为 1 至 {ANNOUNCEMENT_LIMIT} 个字符")
        # Retain the revision on withdrawal so resumed sessions can retire stale guidance.
        now = _now()
        with self._conn() as conn:
            if revision == 0:
                result = conn.execute(
                    """INSERT INTO announcements(room_id, text, revision, updated_at)
                       VALUES (?, ?, 1, ?) ON CONFLICT(room_id) DO NOTHING""",
                    (room_id, text, now),
                )
            else:
                result = conn.execute(
                    """UPDATE announcements SET text = ?, revision = revision + 1, updated_at = ?
                       WHERE room_id = ? AND revision = ?""",
                    (text, now, room_id, revision),
                )
            if not result.rowcount:
                raise AnnouncementConflict()
        return {"text": text, "revision": revision + 1, "updated_at": now}

    def fork_discussion(self, room_id: str, through: int):
        """Copy chat history without jobs, tasks, worktrees or CLI sessions."""
        import shutil
        from hub import artifacts, images
        dest = f"room-{uuid.uuid4().hex[:8]}"
        folder = images.directory(self,dest)
        now = _now()
        try:
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute("SELECT * FROM messages WHERE room_id=? AND id<=? ORDER BY id",
                                    (room_id,through)).fetchall()
                if not rows or rows[-1]["id"] != through:
                    raise ValueError("找不到分叉消息")
                conn.execute("""INSERT INTO rooms(id,title,mode,topic,repo_path,status,created_at,updated_at)
                    SELECT ?,title||?,'discuss',topic,repo_path,'done',?,? FROM rooms WHERE id=?""",
                    (dest,f" · 分支 #{through}",now,now,room_id))
                for table, columns in [
                    ("room_agent_configs","agent_id,model,effort,standby"),
                    ("room_roles","agent_id,role,prompt,notes,revision"),
                    ("announcements","text,revision,updated_at")]:
                    conn.execute(f"INSERT INTO {table}(room_id,{columns}) SELECT ?,{columns} FROM {table} WHERE room_id=?",
                                 (dest,room_id))
                for aid in AGENT_ORDER:
                    conn.execute("INSERT INTO agent_states(room_id,agent_id,status,detail,updated_at) VALUES(?,?,'idle','待命中',?)",
                                 (dest,aid,now))
                mapping, files = {}, set()
                for row in rows:
                    meta = json.loads(row["meta"])
                    meta["inherited"] = True
                    if quote := meta.get("quote"):
                        quote["id"] = mapping[quote["id"]]
                    for item in meta.get("files", []) + [{"key": k} for k in meta.get("originals", [])]:
                        file = artifacts.attachment(images.directory(self,room_id)/"files",item["key"])
                        if file:
                            (folder/"files").mkdir(parents=True,exist_ok=True,mode=0o700)
                            shutil.copyfile(file,folder/"files"/file.name)
                    for key in ("image_inputs","images","native_images"):
                        files.update(meta.get(key) or [])
                    mapping[row["id"]] = conn.execute("""INSERT INTO messages
                        (room_id,sender,content,mentions,tags,elapsed_s,meta,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (dest,row["sender"],row["content"],row["mentions"],row["tags"],row["elapsed_s"],
                         json.dumps(meta,ensure_ascii=False),row["created_at"])).lastrowid
                for path in images.paths(images.directory(self,room_id),files):
                    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
                    shutil.copyfile(path,folder/path.name)
        except Exception:
            shutil.rmtree(folder,ignore_errors=True)
            raise
        return self.get_room(dest)

    def get_message_content(self, room_id: str, message_id: int) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT content FROM messages WHERE room_id = ? AND id = ? AND sender != 'system'",
                (room_id, message_id),
            ).fetchone()
        return row["content"] if row else None

    def list_messages(self, room_id: str, after_id: int = 0) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE room_id = ? AND id > ? ORDER BY id ASC",
                (room_id, after_id),
            ).fetchall()
        return [self._decode_message(dict(r)) for r in rows]

    def _decode_message(self, row: dict[str, Any]) -> dict[str, Any]:
        if row["sender"] == "system":
            row["content"] = system_message(row["content"])
        row["mentions"] = json.loads(row.get("mentions") or "[]")
        row["tags"] = json.loads(row.get("tags") or "[]")
        row["meta"] = json.loads(row.get("meta") or "{}")
        return row

    def add_activity(
        self,
        room_id: str,
        agent_id: str,
        kind: str,
        title: str,
        detail: str = "",
        status: str = "running",
    ) -> dict[str, Any]:
        now = _now()
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO activities (room_id, agent_id, kind, title, detail, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (room_id, agent_id, kind, title[:300], detail[:2000], status, now),
            )
            act_id = cur.lastrowid
            row = conn.execute("SELECT * FROM activities WHERE id = ?", (act_id,)).fetchone()
        return dict(row)

    def update_activity(self, room_id, activity_id, status, detail):
        with self._conn() as conn:
            conn.execute("UPDATE activities SET status=?, detail=? WHERE room_id=? AND id=?",
                         (status, detail[:2000], room_id, activity_id))
            return dict(conn.execute("SELECT * FROM activities WHERE id=? AND room_id=?",
                                     (activity_id, room_id)).fetchone())

    def list_activities(self, room_id: str, limit: int = 160) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM activities WHERE room_id = ? ORDER BY id DESC LIMIT ?
                ) ORDER BY id ASC
                """,
                (room_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def set_agent_state(self, room_id: str, agent_id: str, **fields: Any) -> dict[str, Any]:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [room_id, agent_id]
        with self._conn() as conn:
            conn.execute(
                f"UPDATE agent_states SET {cols} WHERE room_id = ? AND agent_id = ?",
                vals,
            )
            row = conn.execute(
                "SELECT * FROM agent_states WHERE room_id = ? AND agent_id = ?",
                (room_id, agent_id),
            ).fetchone()
        return dict(row)

    def get_agent_states(self, room_id: str) -> dict[str, dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_states WHERE room_id = ?", (room_id,)
            ).fetchall()
        return {r["agent_id"]: dict(r) for r in rows}

    def add_checkpoint(
        self,
        *,
        checkpoint_id: str | None = None,
        room_id: str,
        agent_id: str,
        kind: str = "auto",
        pinned: bool = False,
        label: str = "",
        session_id: str | None = None,
        cursor_msg_id: int = 0,
        turn_count: int = 0,
        model: str = "",
        effort: str = "",
        summary: str = "",
        snapshot_kind: str = "none",
        snapshot_path: str = "",
        source_path: str = "",
        size_bytes: int = 0,
        sha256: str = "",
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        cid = checkpoint_id or f"cp-{uuid.uuid4().hex[:10]}"
        now = _now()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO memory_checkpoints (
                    id, room_id, agent_id, kind, pinned, label, session_id, cursor_msg_id,
                    turn_count, model, effort, summary, snapshot_kind, snapshot_path,
                    source_path, size_bytes, sha256, parent_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid, room_id, agent_id, kind, int(bool(pinned)), (label or "")[:120],
                    session_id, int(cursor_msg_id), int(turn_count), model or "", effort or "",
                    (summary or "")[:360], snapshot_kind, snapshot_path, source_path,
                    int(size_bytes), sha256 or "", parent_id, now,
                ),
            )
            row = conn.execute("SELECT * FROM memory_checkpoints WHERE id = ?", (cid,)).fetchone()
        return dict(row)

    def get_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM memory_checkpoints WHERE id = ?", (checkpoint_id,)).fetchone()
        return dict(row) if row else None

    def list_checkpoints(
        self,
        room_id: str,
        agent_id: str | None = None,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if agent_id:
                rows = conn.execute(
                    """
                    SELECT * FROM memory_checkpoints
                    WHERE room_id = ? AND agent_id = ?
                    ORDER BY pinned DESC, created_at DESC
                    LIMIT ?
                    """,
                    (room_id, agent_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM memory_checkpoints
                    WHERE room_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (room_id, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    def update_checkpoint(
        self,
        checkpoint_id: str,
        *,
        pinned: bool | None = None,
        label: str | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        vals: list[Any] = []
        if pinned is not None:
            sets.append("pinned = ?")
            vals.append(int(bool(pinned)))
        if label is not None:
            sets.append("label = ?")
            vals.append(label.strip()[:120])
        if not sets:
            return self.get_checkpoint(checkpoint_id)
        with self._conn() as conn:
            cur = conn.execute(
                f"UPDATE memory_checkpoints SET {', '.join(sets)} WHERE id = ?",
                (*vals, checkpoint_id),
            )
            if not cur.rowcount:
                return None
            row = conn.execute("SELECT * FROM memory_checkpoints WHERE id = ?", (checkpoint_id,)).fetchone()
        return dict(row) if row else None

    def delete_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM memory_checkpoints WHERE id = ?", (checkpoint_id,)).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM memory_checkpoints WHERE id = ?", (checkpoint_id,))
        return dict(row)

    def upsert_task(
        self,
        room_id: str,
        title: str,
        owner: str | None = None,
        status: str = "todo",
        reviewer: str | None = None,
        notes: str = "",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        tid = task_id or f"task-{uuid.uuid4().hex[:6]}"
        now = _now()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO tasks (id, room_id, title, owner, status, reviewer, notes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title,
                    owner=excluded.owner,
                    status=excluded.status,
                    reviewer=excluded.reviewer,
                    notes=excluded.notes,
                    updated_at=excluded.updated_at
                """,
                (tid, room_id, title, owner, status, reviewer, notes, now),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        return dict(row)

    def list_tasks(self, room_id: str) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE room_id = ? ORDER BY updated_at ASC",
                (room_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def set_file_lease(self, room_id: str, file_path: str, owner: str) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO file_leases (room_id, file_path, owner, acquired_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(room_id, file_path) DO UPDATE SET
                    owner=excluded.owner,
                    acquired_at=excluded.acquired_at
                """,
                (room_id, file_path, owner, _now()),
            )

    def list_file_leases(self, room_id: str) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM file_leases WHERE room_id = ? ORDER BY file_path ASC",
                (room_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def export_collab_snapshot(self, room_id: str, repo_path: str | None = None) -> Path:
        room = self.get_room(room_id)
        if not room:
            raise ValueError(f"Unknown room: {room_id}")
        msgs = self.list_messages(room_id)
        tasks = self.list_tasks(room_id)

        target_dir = (Path(repo_path) / ".collab") if repo_path else (DATA_DIR / "collab")
        target_dir.mkdir(parents=True, exist_ok=True)
        out_path = target_dir / f"{room_id}.md"

        journal = worklog(msgs)
        if journal:
            directory = target_dir / room_id
            directory.mkdir(exist_ok=True)
            header = "# 房间工作记录\n\n<!-- Generated by Harnest -->\n\n"
            for filename in ("WORKLOG.md", "WORKLOG.generated.md"):
                dest = directory / filename
                if dest.is_symlink() or (dest.exists() and not dest.is_file()):
                    continue
                if dest.exists():
                    with dest.open("rb") as existing:
                        if existing.read(len(header.encode())) != header.encode():
                            continue
                temporary = directory / f".{uuid.uuid4().hex}.tmp"
                temporary.write_text(header + journal, encoding="utf-8")
                temporary.replace(dest)
                break

        lines = [
            f"# {room['title']} (`{room['id']}`)",
            "",
            f"- **Mode**: `{room['mode']}`",
            f"- **Status**: `{room['status']}` ({room['turn_count']} turns)",
            f"- **Topic**: {room['topic']}",
            "",
        ]
        if tasks:
            lines.append("## Tasks")
            lines.append("")
            for t in tasks:
                owner = t["owner"] or "unassigned"
                reviewer = f" | reviewer: `{t['reviewer']}`" if t.get("reviewer") else ""
                lines.append(f"- [{t['status']}] **{t['title']}** (owner: `{owner}`{reviewer})")
            lines.append("")

        lines.append("## Transcript")
        lines.append("")
        for m in msgs:
            tags = (" " + " ".join(f"`[{t}]`" for t in m["tags"])) if m["tags"] else ""
            lines.append(f"### `{m['sender']}`{tags}")
            lines.append("")
            lines.append(m["content"])
            lines.append("")

        out_path.write_text("\n".join(lines), encoding="utf-8")
        return out_path

    # ── Shared Documents & Cross-AI Skills ──────────────────────────────

    def _enrich_shared_doc(self, row: dict[str, Any]) -> dict[str, Any]:
        from hub.docs import doc_disk_path
        d = dict(row)
        p = doc_disk_path(self.db_path.parent, scope=d["scope"], slug=d["slug"], room_id=d.get("room_id") or "")
        d["disk_path"] = str(p.resolve())
        return d

    def list_shared_docs(self, *, scope: str = "all", room_id: str = "") -> list[dict[str, Any]]:
        with self._conn() as conn:
            if scope == "global":
                rows = conn.execute(
                    "SELECT * FROM shared_docs WHERE scope = 'global' ORDER BY updated_at DESC"
                ).fetchall()
            elif scope == "room":
                rows = conn.execute(
                    "SELECT * FROM shared_docs WHERE scope = 'room' AND room_id = ? ORDER BY updated_at DESC",
                    (room_id,),
                ).fetchall()
            else:
                if room_id:
                    rows = conn.execute(
                        "SELECT * FROM shared_docs WHERE scope = 'global' OR (scope = 'room' AND room_id = ?) ORDER BY scope DESC, updated_at DESC",
                        (room_id,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM shared_docs ORDER BY scope DESC, updated_at DESC"
                    ).fetchall()
        return [self._enrich_shared_doc(dict(r)) for r in rows]

    def get_shared_doc(self, doc_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM shared_docs WHERE id = ?", (doc_id,)).fetchone()
        return self._enrich_shared_doc(dict(row)) if row else None

    def create_shared_doc(
        self,
        *,
        scope: str = "room",
        room_id: str = "",
        name: str,
        description: str = "",
        mode: str = "skill",
        content: str = "",
        slug: str | None = None,
        source_agent: str = "",
        source_path: str = "",
        updated_by: str = "human",
    ) -> dict[str, Any]:
        from hub.docs import VALID_MODES, VALID_SCOPES, slugify, sync_doc_file

        sc = scope if scope in VALID_SCOPES else "room"
        rid = "" if sc == "global" else (room_id or "")
        md = mode if mode in VALID_MODES else "skill"
        clean_name = (name or "").strip()[:120]
        if not clean_name:
            raise ValueError("文档名称不能为空")
        base_slug = slugify(slug or clean_name)
        now = _now()
        doc_id = f"doc-{uuid.uuid4().hex[:10]}"

        with self._conn() as conn:
            # Ensure slug uniqueness within (scope, room_id)
            candidate = base_slug
            suffix = 2
            while conn.execute(
                "SELECT 1 FROM shared_docs WHERE scope = ? AND room_id = ? AND slug = ?",
                (sc, rid, candidate),
            ).fetchone():
                candidate = f"{base_slug}-{suffix}"
                suffix += 1

            conn.execute(
                """
                INSERT INTO shared_docs (
                    id, scope, room_id, slug, name, description, mode, content,
                    source_agent, source_path, revision, updated_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    doc_id, sc, rid, candidate, clean_name, (description or "").strip()[:300],
                    md, content or "", source_agent or "", source_path or "",
                    updated_by or "human", now, now,
                ),
            )
            conn.execute(
                """
                INSERT INTO shared_doc_versions (doc_id, revision, name, description, content, updated_by, created_at)
                VALUES (?, 1, ?, ?, ?, ?, ?)
                """,
                (doc_id, clean_name, (description or "").strip()[:300], content or "", updated_by or "human", now),
            )
            row = dict(conn.execute("SELECT * FROM shared_docs WHERE id = ?", (doc_id,)).fetchone())

        disk_path = sync_doc_file(self.db_path.parent, row)
        row["disk_path"] = disk_path
        return row

    def update_shared_doc(
        self,
        doc_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        mode: str | None = None,
        content: str | None = None,
        updated_by: str = "human",
    ) -> dict[str, Any] | None:
        from hub.docs import VALID_MODES, sync_doc_file

        existing = self.get_shared_doc(doc_id)
        if not existing:
            return None
        new_name = (name.strip()[:120] if isinstance(name, str) and name.strip() else existing["name"])
        new_desc = (description.strip()[:300] if isinstance(description, str) else existing["description"])
        new_mode = (mode if mode in VALID_MODES else existing["mode"])
        new_content = (content if isinstance(content, str) else existing["content"])
        now = _now()
        new_rev = int(existing["revision"]) + 1

        with self._conn() as conn:
            conn.execute(
                """
                UPDATE shared_docs
                SET name = ?, description = ?, mode = ?, content = ?,
                    revision = ?, updated_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_name, new_desc, new_mode, new_content, new_rev, updated_by or "human", now, doc_id),
            )
            conn.execute(
                """
                INSERT INTO shared_doc_versions (doc_id, revision, name, description, content, updated_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (doc_id, new_rev, new_name, new_desc, new_content, updated_by or "human", now),
            )
            row = dict(conn.execute("SELECT * FROM shared_docs WHERE id = ?", (doc_id,)).fetchone())

        disk_path = sync_doc_file(self.db_path.parent, row)
        row["disk_path"] = disk_path
        return row

    def delete_shared_doc(self, doc_id: str) -> bool:
        from hub.docs import remove_doc_file

        existing = self.get_shared_doc(doc_id)
        if not existing:
            return False
        with self._conn() as conn:
            conn.execute("DELETE FROM shared_doc_versions WHERE doc_id = ?", (doc_id,))
            conn.execute("DELETE FROM shared_docs WHERE id = ?", (doc_id,))
        remove_doc_file(self.db_path.parent, existing)
        return True

    def list_shared_doc_versions(self, doc_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM shared_doc_versions WHERE doc_id = ? ORDER BY revision DESC LIMIT ?",
                (doc_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def restore_shared_doc_version(self, doc_id: str, revision: int, updated_by: str = "human") -> dict[str, Any] | None:
        with self._conn() as conn:
            ver = conn.execute(
                "SELECT * FROM shared_doc_versions WHERE doc_id = ? AND revision = ?",
                (doc_id, int(revision)),
            ).fetchone()
        if not ver:
            return None
        v = dict(ver)
        return self.update_shared_doc(
            doc_id,
            name=v.get("name") or None,
            description=v.get("description"),
            content=v.get("content"),
            updated_by=f"{updated_by} (回退至 v{revision})",
        )
