from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from hub.config import (
    BUILTIN_CATALOG,
    BUILTIN_CATALOG_ORDER,
    AgentProfile,
    ModelOption,
    agents_public_list,
    make_svg_avatar,
    make_svg_card,
)

PROBE_TTL_S = 60.0
_probe_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}

_AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,23}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_RESERVED_IDS = frozenset({"human", "system", "all", "everyone", "starred"})


def validate_agent_id(raw: str) -> str:
    aid = (raw or "").strip().lower()
    if not _AGENT_ID_RE.match(aid) or aid in _RESERVED_IDS:
        raise ValueError("角色 ID 需为 2–24 位小写字母、数字、下划线或短横线，且以字母开头")
    return aid


def _hex_to_soft(accent: str) -> str:
    if not _HEX_COLOR_RE.match(accent):
        return "rgba(100, 116, 139, 0.16)"
    r = int(accent[1:3], 16)
    g = int(accent[3:5], 16)
    b = int(accent[5:7], 16)
    return f"rgba({r}, {g}, {b}, 0.16)"


def _find_binary(binary: str, custom_path: str = "") -> str | None:
    if custom_path:
        expanded = os.path.expanduser(custom_path.strip())
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
        found_custom = shutil.which(expanded)
        if found_custom:
            return found_custom
        return None
    if not binary:
        return None
    found = shutil.which(binary)
    if found:
        return found
    for folder in (
        Path.home() / ".local" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ):
        cand = folder / binary
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _read_version(binary_path: str, version_args: tuple[str, ...] = ("--version",)) -> str:
    if not version_args:
        return ""
    try:
        proc = subprocess.run(
            [binary_path, *version_args],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        if not out:
            return ""
        first_line = out.splitlines()[0].strip()
        return first_line[:64]
    except Exception:
        return ""


def probe_binary(
    binary: str,
    *,
    custom_path: str = "",
    version_args: tuple[str, ...] = ("--version",),
    refresh: bool = False,
) -> dict[str, Any]:
    """Detect whether a CLI binary is installed on the local machine."""
    key = (binary, custom_path.strip())
    now = time.monotonic()
    if not refresh and key in _probe_cache:
        ts, cached = _probe_cache[key]
        if (now - ts) < PROBE_TTL_S:
            return dict(cached)

    path = _find_binary(binary, custom_path=custom_path)
    if not path:
        res = {
            "installed": False,
            "binary_path": None,
            "version": "",
            "probe_status": "missing",
            "probe_note": f"未检测到 `{custom_path or binary}` 命令",
        }
    else:
        ver = _read_version(path, version_args)
        res = {
            "installed": True,
            "binary_path": path,
            "version": ver,
            "probe_status": "ready",
            "probe_note": ver or path,
        }
    _probe_cache[key] = (now, res)
    return dict(res)


def clear_probe_cache() -> None:
    _probe_cache.clear()


def profile_from_custom_row(row: dict[str, Any]) -> AgentProfile:
    aid = row["id"]
    name = row["name"]
    accent = row.get("accent") or "#64748b"
    if not _HEX_COLOR_RE.match(accent):
        accent = "#64748b"
    avatar = row.get("avatar_url") or make_svg_avatar(name, accent)
    card = row.get("avatar_url") or make_svg_card(name, name[:2], accent)
    aliases_raw = row.get("aliases") or [aid]
    if isinstance(aliases_raw, str):
        aliases_list = [a.strip().lower() for a in aliases_raw.split(",") if a.strip()]
    else:
        aliases_list = [str(a).strip().lower() for a in aliases_raw if str(a).strip()]
    if aid not in aliases_list:
        aliases_list.insert(0, aid)

    acp_args_raw = row.get("acp_args") or []
    if isinstance(acp_args_raw, str):
        acp_args = tuple(shlex.split(acp_args_raw))
    else:
        acp_args = tuple(str(x) for x in acp_args_raw if str(x).strip())

    acp_edit_raw = row.get("acp_edit_args") or []
    if isinstance(acp_edit_raw, str):
        acp_edit_args = tuple(shlex.split(acp_edit_raw))
    else:
        acp_edit_args = tuple(str(x) for x in acp_edit_raw if str(x).strip())

    default_model = (row.get("default_model") or "default").strip() or "default"
    model_opts = (ModelOption(default_model, default_model if default_model != "default" else "CLI 默认模型"),)
    role = (row.get("role") or "自定义协作角色").strip()
    prompt_hint = (row.get("system_prompt_hint") or "").strip() or (
        f"You are {name} (in a multi-AI engineering team). Focus on {role}."
    )
    return AgentProfile(
        id=aid,
        name=name,
        harness=row.get("harness") or f"{name} (ACP)",
        auth_mode=row.get("auth_mode") or "自定义",
        role=role,
        accent=accent,
        accent_soft=_hex_to_soft(accent),
        avatar_url=avatar,
        card_url=card,
        character_url=card,
        aliases=tuple(aliases_list),
        default_model=default_model,
        default_effort="default",
        model_options=model_opts,
        effort_options=("default",),
        system_prompt_hint=prompt_hint,
        driver_type="acp",
        binary=(row.get("binary") or "").strip(),
        acp_args=acp_args,
        acp_edit_args=acp_edit_args,
        install_cmd=(row.get("install_cmd") or "").strip(),
        auth_cmd=(row.get("auth_cmd") or "").strip(),
        docs_url=(row.get("docs_url") or "").strip(),
        builtin=False,
        description=(row.get("description") or "用户自定义的 ACP 协议 CLI 角色。").strip(),
    )


def all_profiles(store: Any | None = None) -> tuple[dict[str, AgentProfile], list[str]]:
    """Return merged built-in catalog + user custom agents and their display order."""
    profiles: dict[str, AgentProfile] = dict(BUILTIN_CATALOG)
    order: list[str] = list(BUILTIN_CATALOG_ORDER)
    if store is not None and hasattr(store, "list_custom_agents"):
        for row in store.list_custom_agents():
            prof = profile_from_custom_row(row)
            profiles[prof.id] = prof
            if prof.id not in order:
                order.append(prof.id)
    return profiles, order


def get_profile(agent_id: str, store: Any | None = None) -> AgentProfile | None:
    profiles, _ = all_profiles(store)
    return profiles.get(agent_id)


def alias_to_agent(store: Any | None = None) -> dict[str, str]:
    profiles, _ = all_profiles(store)
    mapping: dict[str, str] = {}
    for aid, prof in profiles.items():
        mapping[aid.lower()] = aid
        for alias in prof.aliases:
            mapping[alias.lower()] = aid
    return mapping


def catalog_entries(store: Any | None = None, *, refresh: bool = False) -> list[dict[str, Any]]:
    """Return full character roster with live probe status and unlock state."""
    profiles, order = all_profiles(store)
    prefs = store.get_agent_preferences() if (store is not None and hasattr(store, "get_agent_preferences")) else {}
    configs = store.get_agent_configs() if store is not None else {}
    base_list = agents_public_list(configs, profiles=profiles, order=order)

    enriched: list[dict[str, Any]] = []
    for item in base_list:
        aid = item["id"]
        prof = profiles[aid]
        pref = prefs.get(aid) or {}
        custom_binary = str(pref.get("custom_binary") or "").strip()
        probe = probe_binary(
            prof.binary,
            custom_path=custom_binary,
            version_args=prof.version_args,
            refresh=refresh,
        )
        enabled_pref = pref.get("enabled")
        enabled = True if enabled_pref is None else bool(enabled_pref)
        unlocked = bool(probe["installed"] and enabled)
        enriched.append(
            {
                **item,
                **probe,
                "custom_binary": custom_binary,
                "enabled": enabled,
                "unlocked": unlocked,
                "acp_args": list(prof.acp_args),
                "acp_edit_args": list(prof.acp_edit_args),
            }
        )
    return enriched


def unlocked_agents(store: Any | None = None, *, refresh: bool = False) -> list[dict[str, Any]]:
    """Return only unlocked (installed + enabled) agents for the active roster."""
    return [entry for entry in catalog_entries(store, refresh=refresh) if entry["unlocked"]]


def room_agents_public_list(store: Any, room_id: str) -> list[dict[str, Any]]:
    """Return the public agent list for a specific room (preserving room member order)."""
    profiles, order = all_profiles(store)
    cfgs = store.room_configs(room_id)
    room_order = [aid for aid in order if aid in cfgs]
    for aid in cfgs:
        if aid in profiles and aid not in room_order:
            room_order.append(aid)
    return agents_public_list(cfgs, profiles=profiles, order=room_order)
