from __future__ import annotations

import asyncio
from pathlib import Path
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from hub import artifacts, images, memory, registry, roles

from hub.config import ASSETS_DIR, ROOT_DIR, WEB_DIR
from hub.db import ANNOUNCEMENT_LIMIT, AnnouncementConflict, Store
from hub.orchestrator import Orchestrator, extract_mentions
from hub.squads import SquadRegistry
from hub.watch import WatchEvent, Watcher, format_wake_message
from hub.worktree import WorktreeManager


@asynccontextmanager
async def lifespan(app):
    store.recover_watches()
    task = asyncio.create_task(watcher.run())
    app.state.monitor = task
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Harnest Local Hub", version="0.4.0", lifespan=lifespan)
store = Store()
squad_registry = SquadRegistry()


def present_message(message):
    if message.get("sender") in ("system", "human"):
        return message
    raw = message.get("content", "")
    display = artifacts.display_text(raw)
    return {**message, "display_content": display} if display != raw else message


class ConnectionManager:
    def __init__(self) -> None:
        self.streams = {}
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._clients.add(ws)

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(ws)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        rid = payload.get("room_id")
        data = payload.get("data", {})
        if payload.get("type") == "turn_stream" and data.get("text"):
            data = {**data, "text": artifacts.display_text(data["text"])}
            payload = {**payload, "data": data}
        if payload.get("type") == "message" and data.get("message"):
            payload = {**payload, "data": {**data, "message": present_message(data["message"])}}
        if payload.get("type") == "turn_stream" and not data.get("done"):
            self.streams[rid] = data
        elif payload.get("type") == "turn_stream" or (
                payload.get("type") == "runner_state" and not data.get("is_running")):
            self.streams.pop(rid, None)
        async with self._lock:
            clients = list(self._clients)
        stale: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        if stale:
            async with self._lock:
                for ws in stale:
                    self._clients.discard(ws)


class RoomRunner:
    """Manages active background continuous loops inside the server process with instant pause/cancel."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancels: dict[str, asyncio.Event] = {}

    def is_running(self, room_id: str) -> bool:
        t = self._tasks.get(room_id)
        return bool(t and not t.done())

    def running_room_ids(self) -> list[str]:
        return [rid for rid, t in self._tasks.items() if not t.done()]

    def start(self, room_id: str, coro_factory) -> None:
        if self.is_running(room_id):
            raise HTTPException(status_code=409, detail="该房间当前已在运行中")
        cancel_ev = asyncio.Event()
        self._cancels[room_id] = cancel_ev

        async def _wrapped() -> None:
            try:
                await coro_factory(cancel_ev)
            except Exception as exc:
                store.update_room(room_id, status="failed")
                err_msg = store.add_message(room_id, sender="system", content=f"⚠️ 后台运行异常：{exc}")
                await ws_manager.broadcast({"type": "message", "room_id": room_id, "data": {"message": err_msg}})
                await ws_manager.broadcast({"type": "room_updated", "room_id": room_id, "data": {"room": store.get_room(room_id)}})
            finally:
                self._tasks.pop(room_id, None)
                self._cancels.pop(room_id, None)
                await ws_manager.broadcast({"type": "runner_state", "room_id": room_id, "data": {"is_running": False}})

        self._tasks[room_id] = asyncio.create_task(_wrapped())

    def stop(self, room_id: str) -> bool:
        ev = self._cancels.get(room_id)
        if ev:
            ev.set()
            return True
        return False


ws_manager = ConnectionManager()
runner = RoomRunner()


class AgentConfigPatch(BaseModel):
    agent_id: str
    model: str | None = None
    effort: str | None = None


class RoomConfigPatch(AgentConfigPatch):
    standby: bool | None = None
    on_demand: bool | None = None


class AttachedFile(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    data: str = Field(max_length=11200000)


class ContinueRoomReq(BaseModel):
    files: list[AttachedFile] = Field(default_factory=list, max_length=6)
    quote_id: int | None = None
    excerpt: str = Field(default="", max_length=4000)
    images: list[str] = Field(default_factory=list, max_length=images.MAX_IMAGES)
    message: str = ""
    run_mode: str = "auto"               # 'direct' (点名快问) | 'auto' (自动推进)
    claude_policy: str = "on_demand"     # 'on_demand' | 'unlimited' | 'disabled'
    allow_edits: bool = False
    first_speaker: str = "gpt"


def _worktrees_for_room(room: dict[str, Any], states: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    repo_path = room.get("repo_path")
    if not repo_path or room.get("mode") != "dev":
        return []
    try:
        mgr = WorktreeManager(repo_path, room["id"])
        return mgr.snapshot_all(states)
    except Exception:
        return []


def _public_agents(*, refresh: bool = False) -> list[dict[str, Any]]:
    return registry.unlocked_agents(store, refresh=refresh)


def _catalog_payload(*, refresh: bool = False) -> dict[str, Any]:
    entries = registry.catalog_entries(store, refresh=refresh)
    unlocked = [e for e in entries if e["unlocked"]]
    installed = [e for e in entries if e["installed"]]
    return {
        "catalog": entries,
        "agents": unlocked,
        "unlocked_count": len(unlocked),
        "installed_count": len(installed),
        "total_count": len(entries),
        "default_repo_path": str(ROOT_DIR),
    }


@app.get("/api/health")
async def api_health() -> dict[str, Any]:
    monitor = getattr(app.state, "monitor", None)
    return {"ok": bool(monitor and not monitor.done()), "agents": _public_agents(),
            "waiting": store.has_waiting_jobs(), "running_rooms": runner.running_room_ids()}


@app.get("/api/agents")
async def api_agents() -> dict[str, Any]:
    payload = _catalog_payload(refresh=False)
    return {
        "agents": payload["agents"],
        "unlocked_count": payload["unlocked_count"],
        "installed_count": payload["installed_count"],
        "total_count": payload["total_count"],
        "default_repo_path": payload["default_repo_path"],
    }


@app.get("/api/agents/catalog")
async def api_agents_catalog(refresh: bool = False) -> dict[str, Any]:
    return await asyncio.to_thread(_catalog_payload, refresh=refresh)


@app.post("/api/agents/probe")
async def api_probe_agents() -> dict[str, Any]:
    payload = await asyncio.to_thread(_catalog_payload, refresh=True)
    await ws_manager.broadcast({"type": "agents_updated", "room_id": None, "data": {"agents": payload["agents"]}})
    return {"ok": True, **payload}


class AgentPreferencePatch(BaseModel):
    enabled: bool | None = None
    custom_binary: str | None = Field(default=None, max_length=400)


@app.patch("/api/agents/{agent_id}/preference")
async def api_update_agent_preference(agent_id: str, body: AgentPreferencePatch) -> dict[str, Any]:
    if not registry.get_profile(agent_id, store):
        raise HTTPException(status_code=404, detail=f"未知角色: {agent_id}")
    store.set_agent_preference(agent_id, enabled=body.enabled, custom_binary=body.custom_binary)
    payload = await asyncio.to_thread(_catalog_payload, refresh=True)
    await ws_manager.broadcast({"type": "agents_updated", "room_id": None, "data": {"agents": payload["agents"]}})
    return {"ok": True, **payload}


class CustomAgentCreateReq(BaseModel):
    id: str = Field(min_length=2, max_length=24)
    name: str = Field(min_length=1, max_length=40)
    binary: str = Field(min_length=1, max_length=300)
    acp_args: list[str] = Field(default_factory=lambda: ["acp"])
    acp_edit_args: list[str] = Field(default_factory=list)
    role: str = Field(default="自定义协作角色", max_length=80)
    accent: str = Field(default="#64748b", max_length=16)
    auth_mode: str = Field(default="自定义", max_length=24)
    aliases: list[str] = Field(default_factory=list)
    default_model: str = Field(default="default", max_length=80)
    system_prompt_hint: str = Field(default="", max_length=1200)
    description: str = Field(default="", max_length=300)
    install_cmd: str = Field(default="", max_length=300)
    auth_cmd: str = Field(default="", max_length=300)


@app.post("/api/agents/custom")
async def api_create_custom_agent(body: CustomAgentCreateReq) -> dict[str, Any]:
    try:
        aid = registry.validate_agent_id(body.id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if aid in registry.BUILTIN_CATALOG:
        raise HTTPException(status_code=409, detail=f"角色 ID `{aid}` 与内置角色冲突，请换一个 ID")
    store.upsert_custom_agent(
        agent_id=aid,
        name=body.name.strip(),
        binary=body.binary.strip(),
        acp_args=[a.strip() for a in body.acp_args if a.strip()],
        acp_edit_args=[a.strip() for a in body.acp_edit_args if a.strip()],
        role=body.role.strip() or "自定义协作角色",
        accent=body.accent.strip() or "#64748b",
        auth_mode=body.auth_mode.strip() or "自定义",
        aliases=[a.strip().lower() for a in body.aliases if a.strip()] or [aid],
        default_model=body.default_model.strip() or "default",
        system_prompt_hint=body.system_prompt_hint.strip(),
        description=body.description.strip(),
        install_cmd=body.install_cmd.strip(),
        auth_cmd=body.auth_cmd.strip(),
    )
    payload = await asyncio.to_thread(_catalog_payload, refresh=True)
    await ws_manager.broadcast({"type": "agents_updated", "room_id": None, "data": {"agents": payload["agents"]}})
    return {"ok": True, "agent_id": aid, **payload}


@app.delete("/api/agents/custom/{agent_id}")
async def api_delete_custom_agent(agent_id: str) -> dict[str, Any]:
    if agent_id in registry.BUILTIN_CATALOG:
        raise HTTPException(status_code=400, detail="内置角色不能删除，可以在角色库中关闭启用开关")
    if not store.delete_custom_agent(agent_id):
        raise HTTPException(status_code=404, detail="自定义角色不存在")
    payload = await asyncio.to_thread(_catalog_payload, refresh=True)
    await ws_manager.broadcast({"type": "agents_updated", "room_id": None, "data": {"agents": payload["agents"]}})
    return {"ok": True, **payload}


@app.patch("/api/agents/config")
async def api_update_agent_config(body: AgentConfigPatch) -> dict[str, Any]:
    if not registry.get_profile(body.agent_id, store):
        raise HTTPException(status_code=400, detail=f"Unknown agent_id: {body.agent_id}")
    updated = store.set_agent_config(body.agent_id, model=body.model, effort=body.effort)

    agents = _public_agents()
    await ws_manager.broadcast({"type": "agents_updated", "room_id": None, "data": {"agents": agents}})
    return {"ok": True, "config": updated, "agents": agents}


@app.patch("/api/rooms/{room_id}/agents/config")
async def api_update_room_config(room_id: str, body: RoomConfigPatch) -> dict[str, Any]:
    try:
        store.patch_room_config(
            room_id,
            body.agent_id,
            model=body.model,
            effort=body.effort,
            standby=body.standby,
            on_demand=body.on_demand,
        )
    except KeyError:
        raise HTTPException(404, "房间不存在")
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    data = {"agents": registry.room_agents_public_list(store, room_id)}
    await ws_manager.broadcast({"type": "agents_updated", "room_id": room_id, "data": data})
    return data


@app.post("/api/rooms/{room_id}/agents/{agent_id}")
async def api_add_room_agent(room_id: str, agent_id: str) -> dict[str, Any]:
    try:
        store.ensure_room_agent(room_id, agent_id)
    except KeyError:
        raise HTTPException(404, "房间不存在")
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    data = {"agents": registry.room_agents_public_list(store, room_id)}
    await ws_manager.broadcast({"type": "agents_updated", "room_id": room_id, "data": data})
    return {"ok": True, **data}


@app.delete("/api/rooms/{room_id}/agents/{agent_id}")
async def api_remove_room_agent(room_id: str, agent_id: str) -> dict[str, Any]:
    if runner.is_running(room_id):
        raise HTTPException(409, "房间正在运行，请先暂停再移出成员")
    try:
        store.remove_room_agent(room_id, agent_id)
    except KeyError:
        raise HTTPException(404, "房间或成员不存在")
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    data = {"agents": registry.room_agents_public_list(store, room_id)}
    await ws_manager.broadcast({"type": "agents_updated", "room_id": room_id, "data": data})
    return {"ok": True, **data}


class CreateRoomReq(BaseModel):
    title: str = Field(default="", max_length=120)
    mode: str = Field(default="discuss")          # 'discuss' | 'dev'
    topic: str = Field(default="", max_length=4000)
    repo_path: str | None = Field(default=None, max_length=600)
    agent_ids: list[str] | None = None
    standby_agents: list[str] = Field(default_factory=list)
    on_demand_agents: list[str] | None = None


@app.post("/api/rooms")
async def api_create_room(body: CreateRoomReq) -> dict[str, Any]:
    mode = body.mode if body.mode in ("discuss", "dev") else "discuss"
    repo_raw = (body.repo_path or "").strip()
    resolved_repo: str | None = None
    if repo_raw:
        p = Path(repo_raw).expanduser().resolve()
        if not p.exists() or not p.is_dir():
            raise HTTPException(status_code=422, detail=f"工作目录不存在：{repo_raw}")
        resolved_repo = str(p)
    elif mode == "dev":
        resolved_repo = str(ROOT_DIR)

    profiles, _ = registry.all_profiles(store)
    if body.agent_ids is not None:
        chosen = [aid for aid in body.agent_ids if aid in profiles]
        if not chosen:
            raise HTTPException(status_code=422, detail="请至少选择 1 位已解锁的 AI 成员")
    else:
        unlocked = [e["id"] for e in _public_agents()]
        chosen = unlocked or list(profiles.keys())[:3]

    standby = [aid for aid in body.standby_agents if aid in chosen]
    if len(standby) >= len(chosen):
        raise HTTPException(status_code=422, detail="不能把所有成员都设为待命，至少保留 1 位活跃成员")

    title = body.title.strip()
    if not title:
        if body.topic.strip():
            t = " ".join(body.topic.strip().split())
            title = t[:36] + ("…" if len(t) > 36 else "")
        elif resolved_repo:
            title = f"{Path(resolved_repo).name} · 新对话"
        else:
            title = "新协作房间"

    room = store.create_room(
        title=title,
        mode=mode,
        topic=body.topic.strip(),
        repo_path=resolved_repo,
        agent_ids=chosen,
        standby_agents=standby,
        on_demand_agents=body.on_demand_agents,
        initial_status="idle",
    )
    room_agents = registry.room_agents_public_list(store, room["id"])
    await ws_manager.broadcast({"type": "room_created", "room_id": room["id"], "data": {"room": room}})
    return {"ok": True, "room": room, "agents": room_agents}


class RoleInput(BaseModel):
    notes: str = Field(max_length=1600)


class RoleEdit(RoleInput):
    prompt: str
    keywords: list[str]
    revision: int = Field(ge=0)


def role_room(room_id, agent_id):
    configs = store.room_configs(room_id)
    if not registry.get_profile(agent_id, store) or agent_id not in configs:
        raise HTTPException(404, "房间或成员不存在")
    return configs


draft_lock = asyncio.Lock()


@app.post("/api/rooms/{room_id}/roles/{agent_id}/draft")
async def role_draft(room_id: str, agent_id: str, body: RoleInput):
    configs = role_room(room_id, agent_id)
    gpt = configs.get("gpt")
    if not body.notes.strip():
        raise HTTPException(422, "请先描述你希望的角色")
    if not gpt or gpt["standby"]:
        raise HTTPException(409, "本房间 GPT 正在待命或未加入，可手动编辑或先解除待命")
    if draft_lock.locked():
        raise HTTPException(409, "正在生成其他角色草稿，请稍后重试")
    prof = registry.get_profile(agent_id, store)
    async with draft_lock:
        try:
            return await roles.draft(agent_id, body.notes.strip(), member_name=prof.name if prof else agent_id)
        except asyncio.TimeoutError:
            raise HTTPException(504, "生成超时，原稿已保留")
        except (OSError, ValueError, RuntimeError):
            raise HTTPException(502, "GPT 未能生成有效草稿，请检查 Codex 登录或额度，也可手动编辑")


@app.put("/api/rooms/{room_id}/roles/{agent_id}")
async def save_role(room_id: str, agent_id: str, body: RoleEdit):
    role_room(room_id, agent_id)
    try:
        prompt, role = roles.normalize(body.prompt, body.keywords)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    if not store.save_role(room_id, agent_id, role, prompt, body.notes.strip(), body.revision):
        raise HTTPException(409, "角色已在其他页面更新，请重新打开设置后再编辑")
    data = {"agents": registry.room_agents_public_list(store, room_id)}
    await ws_manager.broadcast({"type": "agents_updated", "room_id": room_id, "data": data})
    return data


@app.get("/api/rooms")
async def api_rooms() -> dict[str, Any]:
    rooms = store.list_rooms(limit=40)
    running = set(runner.running_room_ids())
    for r in rooms:
        r["is_running"] = r["id"] in running
    return {"rooms": rooms}


@app.get("/api/squads")
async def api_squads() -> dict[str, Any]:
    return {"squads": squad_registry.list_all()}


@app.api_route("/api/rooms/{room_id}/messages/{message_id}/artifact", methods=["GET", "HEAD"])
async def message_artifact(room_id: str, message_id: int, href: str) -> FileResponse:
    room = store.get_room(room_id)
    missing = HTTPException(status_code=404, detail="文件不存在或不在当前房间项目内")
    if not room or not room.get("repo_path"):
        raise missing
    content = store.get_message_content(room_id, message_id)
    if not content or not any(ref == href for _, ref in artifacts.links(content)):
        raise missing
    try:
        path, ext = artifacts.resolve(room["repo_path"], href)
    except (ValueError, RuntimeError, OSError):
        raise missing
    if ext in artifacts.DOWNLOAD:
        return FileResponse(path, filename=path.name, content_disposition_type="attachment",
                            media_type="application/octet-stream", headers={
                                "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})
    if ext in artifacts.TEXT:
        if path.stat().st_size > 2_000_000:
            raise HTTPException(413, "文本超过 2 MB，请在本地打开")
        return FileResponse(path, media_type="text/plain", headers={
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})
    if ext in {"pdf","mp4","webm","mp3","wav"}:
        return FileResponse(path, headers={"X-Content-Type-Options": "nosniff",
                                           "Content-Security-Policy": "frame-ancestors 'self'",
                                           "Cache-Control": "no-store"})
    # Interactive reports may run their own scripts, isolated from the hub and network.
    return FileResponse(path, filename=path.name, content_disposition_type="inline", headers={
        "Content-Security-Policy": "sandbox allow-scripts allow-downloads; default-src 'none'; "
                                   "script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                   "img-src data: blob:; base-uri 'none'; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    })


@app.get("/api/rooms/{room_id}")
async def api_room_detail(room_id: str) -> dict[str, Any]:
    room = store.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    messages = store.list_messages(room_id)
    activities = store.list_activities(room_id, limit=180)
    states = store.get_agent_states(room_id)
    tasks = store.list_tasks(room_id)
    leases = store.list_file_leases(room_id)
    worktrees = await asyncio.to_thread(_worktrees_for_room, room, states)
    return {
        "room": room,
        "watch": store.get_watch(room_id),
        "messages": [present_message(m) for m in messages],
        "download_extensions": sorted(artifacts.DOWNLOAD),
        "chat_v2": True,
        "live_stream": ws_manager.streams.get(room_id),
        "announcement": store.get_announcement(room_id),
        "announcement_limit": ANNOUNCEMENT_LIMIT,
        "activities": activities,
        "agent_states": states,
        "tasks": tasks,
        "leases": leases,
        "worktrees": worktrees,
        "is_running": runner.is_running(room_id),
        "agents": registry.room_agents_public_list(store, room_id),
    }


@app.put("/api/rooms/{room_id}/pinned")
async def api_pin_room(room_id: str, pinned: bool) -> dict[str, Any]:
    if not store.get_room(room_id):
        raise HTTPException(status_code=404, detail="Room not found")
    store.pin_room(room_id, pinned)
    await ws_manager.broadcast({"type": "room_order_changed", "room_id": room_id, "data": {}})
    return await api_rooms()


class AnnouncementRequest(BaseModel):
    text: str | None
    revision: int


@app.get("/api/rooms/{room_id}/announcement")
async def api_get_announcement(room_id: str) -> dict[str, Any]:
    if not store.get_room(room_id):
        raise HTTPException(status_code=404, detail="Room not found")
    return store.get_announcement(room_id)


@app.put("/api/rooms/{room_id}/announcement")
async def api_set_announcement(room_id: str, body: AnnouncementRequest) -> dict[str, Any]:
    if not store.get_room(room_id):
        raise HTTPException(status_code=404, detail="Room not found")
    try:
        announcement = store.set_announcement(room_id, body.text, body.revision)
    except AnnouncementConflict:
        raise HTTPException(status_code=409, detail="公告已在其他窗口更新，请复制草稿后重新打开")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await ws_manager.broadcast({
        "type": "announcement_updated", "room_id": room_id, "data": {"announcement": announcement}
    })
    return announcement


@app.post("/api/rooms/{room_id}/messages/{message_id}/fork")
async def fork_discussion(room_id: str, message_id: int):
    try:
        room = await asyncio.to_thread(store.fork_discussion, room_id, message_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error
    await ws_manager.broadcast({"type":"room_created","room_id":room["id"],"data":{"room":room}})
    return room


@app.get("/api/rooms/{room_id}/attachments/{key}")
async def room_file(room_id: str, key: str):
    path = artifacts.attachment(images.directory(store,room_id)/"files",key)
    if not path:
        raise HTTPException(404, "附件不存在")
    ext = path.suffix[1:]
    return FileResponse(path, media_type="text/plain" if ext in artifacts.TEXT else None, headers={
        "Content-Security-Policy":"default-src 'none'; frame-ancestors 'self'",
        "X-Content-Type-Options":"nosniff", "Cache-Control":"private, no-store"})


@app.get("/api/rooms/{room_id}/images/{name}")
async def room_image(room_id: str, name: str):
    files = images.paths(images.directory(store, room_id), [name])
    if not files:
        raise HTTPException(404, "图片不存在")
    return FileResponse(files[0], headers={"Cache-Control": "private, no-store"})


class CheckpointCreateReq(BaseModel):
    label: str = Field(default="", max_length=120)
    pinned: bool = True


class CheckpointPatchReq(BaseModel):
    pinned: bool | None = None
    label: str | None = Field(default=None, max_length=120)


class CheckpointRestoreReq(BaseModel):
    checkpoint_id: str
    mode: str = "fork"
    cursor_msg_id: int | None = None


class MemoryResetReq(BaseModel):
    rollback_messages: int = Field(default=6, ge=0, le=50)
    with_bridge: bool = True


def _ensure_memory_room_idle(room_id: str) -> dict[str, Any]:
    room = store.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="房间不存在")
    if runner.is_running(room_id):
        raise HTTPException(status_code=409, detail="房间正在运行，请先暂停再操作记忆存档")
    return room


@app.get("/api/rooms/{room_id}/memory")
async def api_list_memory(room_id: str, agent_id: str | None = None) -> dict[str, Any]:
    if not store.get_room(room_id):
        raise HTTPException(status_code=404, detail="房间不存在")
    if agent_id and not registry.get_profile(agent_id, store):
        raise HTTPException(status_code=400, detail="未知成员")
    return {
        "checkpoints": store.list_checkpoints(room_id, agent_id=agent_id, limit=60),
        "agent_states": store.get_agent_states(room_id),
    }


@app.post("/api/rooms/{room_id}/memory/{agent_id}/checkpoint")
async def api_create_checkpoint(room_id: str, agent_id: str, body: CheckpointCreateReq) -> dict[str, Any]:
    _ensure_memory_room_idle(room_id)
    if not registry.get_profile(agent_id, store):
        raise HTTPException(status_code=400, detail="未知成员")
    cp = await asyncio.to_thread(
        memory.capture_checkpoint,
        store,
        room_id,
        agent_id,
        kind="manual",
        pinned=body.pinned,
        label=body.label.strip(),
    )
    await ws_manager.broadcast({"type": "memory_updated", "room_id": room_id, "data": {"agent_id": agent_id}})
    return {
        "ok": True,
        "checkpoint": cp,
        "checkpoints": store.list_checkpoints(room_id, agent_id=agent_id, limit=60),
    }


@app.post("/api/rooms/{room_id}/memory/{agent_id}/restore")
async def api_restore_checkpoint(room_id: str, agent_id: str, body: CheckpointRestoreReq) -> dict[str, Any]:
    _ensure_memory_room_idle(room_id)
    if not registry.get_profile(agent_id, store):
        raise HTTPException(status_code=400, detail="未知成员")
    try:
        res = await asyncio.to_thread(
            memory.apply_checkpoint,
            store,
            room_id,
            agent_id,
            body.checkpoint_id,
            mode=body.mode,
            cursor_msg_id=body.cursor_msg_id,
            registry=squad_registry,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    prof = registry.get_profile(agent_id, store)
    agent_name = prof.name if prof else agent_id
    cp = res["checkpoint"]
    cp_label = cp.get("label") or f"第 {cp['turn_count']} 轮"
    verb = "分叉恢复" if body.mode == "fork" else "原位回退"
    sid_note = f"新会话 `{res['new_session_id'][:8]}…`" if res["new_session_id"] else "全新会话（含记忆桥接）"
    sys_msg = store.add_message(
        room_id,
        sender="system",
        content=f"已为 {agent_name} 从存档点「{cp_label}」{verb}为{sid_note}（游标 #{res['cursor_msg_id']}）。",
        meta={"memory_event": True, "agent_id": agent_id, "checkpoint_id": cp["id"], "mode": body.mode},
    )
    await ws_manager.broadcast({"type": "agent_state", "room_id": room_id, "data": {"state": res["state"]}})
    await ws_manager.broadcast({"type": "message", "room_id": room_id, "data": {"message": sys_msg}})
    await ws_manager.broadcast({"type": "memory_updated", "room_id": room_id, "data": {"agent_id": agent_id}})
    return {
        "ok": True,
        **res,
        "checkpoints": store.list_checkpoints(room_id, agent_id=agent_id, limit=60),
    }


@app.post("/api/rooms/{room_id}/memory/{agent_id}/reset")
async def api_reset_memory(room_id: str, agent_id: str, body: MemoryResetReq) -> dict[str, Any]:
    _ensure_memory_room_idle(room_id)
    if not registry.get_profile(agent_id, store):
        raise HTTPException(status_code=400, detail="未知成员")
    res = await asyncio.to_thread(
        memory.reset_agent_memory,
        store,
        room_id,
        agent_id,
        rollback_messages=body.rollback_messages,
        with_bridge=body.with_bridge,
        registry=squad_registry,
    )
    prof = registry.get_profile(agent_id, store)
    agent_name = prof.name if prof else agent_id
    bridge_note = "（已附带记忆桥接）" if body.with_bridge else "（纯空白上下文）"
    sys_msg = store.add_message(
        room_id,
        sender="system",
        content=f"已为 {agent_name} 重置为新会话{bridge_note}，游标位于 #{res['cursor_msg_id']}（旧记忆已自动留存保护点）。",
        meta={"memory_event": True, "agent_id": agent_id, "mode": "reset"},
    )
    await ws_manager.broadcast({"type": "agent_state", "room_id": room_id, "data": {"state": res["state"]}})
    await ws_manager.broadcast({"type": "message", "room_id": room_id, "data": {"message": sys_msg}})
    await ws_manager.broadcast({"type": "memory_updated", "room_id": room_id, "data": {"agent_id": agent_id}})
    return {
        "ok": True,
        **res,
        "checkpoints": store.list_checkpoints(room_id, agent_id=agent_id, limit=60),
    }


@app.patch("/api/rooms/{room_id}/memory/checkpoints/{checkpoint_id}")
async def api_patch_checkpoint(room_id: str, checkpoint_id: str, body: CheckpointPatchReq) -> dict[str, Any]:
    cp = store.get_checkpoint(checkpoint_id)
    if not cp or cp["room_id"] != room_id:
        raise HTTPException(status_code=404, detail="存档点不存在")
    updated = store.update_checkpoint(checkpoint_id, pinned=body.pinned, label=body.label)
    await ws_manager.broadcast({"type": "memory_updated", "room_id": room_id, "data": {"agent_id": cp["agent_id"]}})
    return {"ok": True, "checkpoint": updated}


@app.delete("/api/rooms/{room_id}/memory/checkpoints/{checkpoint_id}")
async def api_delete_checkpoint(room_id: str, checkpoint_id: str) -> dict[str, Any]:
    _ensure_memory_room_idle(room_id)
    cp = store.get_checkpoint(checkpoint_id)
    if not cp or cp["room_id"] != room_id:
        raise HTTPException(status_code=404, detail="存档点不存在")
    await asyncio.to_thread(memory.remove_checkpoint, store, checkpoint_id)
    await ws_manager.broadcast({"type": "memory_updated", "room_id": room_id, "data": {"agent_id": cp["agent_id"]}})
    return {"ok": True}


@app.post("/api/rooms/{room_id}/continue")
async def api_continue_room(room_id: str, body: ContinueRoomReq) -> dict[str, Any]:
    room = store.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    existing_watch = store.get_watch(room_id)
    if existing_watch:
        if existing_watch["phase"] == "claimed":
            raise HTTPException(409, "后台监控唤醒正在执行中，请稍候。")
        if not body.message.strip() and not body.images and not body.files:
            raise HTTPException(409, "房间正在监控后台任务，请输入插话内容，或使用上方监控按钮操作。")
    configs = store.room_configs(room_id)
    mentions = extract_mentions(
        body.message,
        speaker="human",
        allowed_agents=list(configs.keys()),
        alias_map=registry.alias_to_agent(store),
    )
    targets = mentions or list(configs)
    on_demand_set = {a for a, cfg in configs.items() if cfg.get("on_demand")}
    if body.claude_policy == "unlimited":
        on_demand_set.discard("claude")
    elif body.claude_policy == "on_demand" and "claude" in configs:
        on_demand_set.add("claude")
    if not mentions and body.run_mode == "auto":
        targets = [a for a in targets if a not in on_demand_set or a == body.first_speaker]
    if not any(a in configs and not configs[a]["standby"] and not (a == "claude" and body.claude_policy == "disabled")
               for a in targets):
        raise HTTPException(409, "没有可调用的主力成员，请解除待命/按需限制，或在消息中 @指定成员")

    files = []
    if len(body.files)+len(body.images)>6:
        raise HTTPException(422, "最多 6 个附件")
    if body.files:
        try:
            files = await asyncio.to_thread(artifacts.store_files, images.directory(store,room_id)/"files",body.files)
        except ValueError as exc:
            raise HTTPException(422,"附件无效，请检查文件格式、大小或 UTF-8 编码") from exc
        if not body.message.strip():
            body.message = "请分析附件。"
    originals = []
    if body.images:
        try:
            body.images = await asyncio.to_thread(images.uploads, images.directory(store, room_id), body.images, originals)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not body.message.strip():
            body.message = "请分析随附的图片。"
    quote = None
    if body.quote_id is not None:
        target = next((m for m in store.list_messages(room_id, after_id=body.quote_id-1)
                       if m["id"] == body.quote_id and m["sender"] != "system"), None)
        if not target or not body.message.strip():
            raise HTTPException(422, "引用无效或缺少追问")
        quote = dict(id=target["id"], sender=target["sender"], text=target["content"][:16000],
                     excerpt=body.excerpt, files=target["meta"].get("files",[]), images=target["meta"].get("images", []))
    start_turn(room, body, interject_watch=existing_watch, quote=quote, files=files, originals=originals)
    await ws_manager.broadcast({"type": "runner_state", "room_id": room_id, "data": {"is_running": True}})
    return {"ok": True, "room_id": room_id, "is_running": True}


def start_turn(room, body, job=None, interject_watch=None, quote=None, files=None, originals=None):
    room_id = room["id"]
    if job:
        limits = dict(wake_token=job["token"], max_turns=job["remaining"],
                      claude_max_turns=job["claude_left"])
    elif interject_watch:
        limits = dict(interject_watch_token=interject_watch["token"])
    else:
        limits = {}
    # Infer squad_id if linked via default_room_id or repo_path
    squad_id = room.get("squad_id")
    if not squad_id and room.get("mode") == "squad":
        for sq in squad_registry.list_all():
            if sq.get("default_room_id") == room_id or sq.get("workspace") == room.get("repo_path"):
                squad_id = sq["id"]
                store.update_room(room_id, squad_id=squad_id)
                break

    async def _on_event(payload: dict[str, Any]) -> None:
        if job and payload["type"] == "room_updated":
            await ws_manager.broadcast({"type": "runner_state", "room_id": room_id, "data": {"is_running": True}})
        await ws_manager.broadcast(payload)

    async def execute(cancel_ev: asyncio.Event):
        orch = Orchestrator(store=store, on_event=_on_event)
        if squad_id:
            return await orch.run_squad(
                squad_id=squad_id,
                topic=body.message, image_names=body.images, quote=quote, files=files, originals=originals,
                **limits,
                room_id=room_id,
                run_mode=body.run_mode,
                first_speaker=body.first_speaker,
                claude_policy=body.claude_policy,
                allow_edits_override=body.allow_edits,
                registry=squad_registry,
                cancel_event=cancel_ev,
                verbose=True,
            )
        return await orch.run_room(
            topic=body.message, image_names=body.images, quote=quote, files=files, originals=originals,
            **limits,
            mode=room["mode"],
            repo_path=room.get("repo_path"),
            room_id=room_id,
            run_mode=body.run_mode,
            first_speaker=body.first_speaker,
            claude_policy=body.claude_policy,
            allow_edits=body.allow_edits,
            cancel_event=cancel_ev,
            verbose=True,
        )

    async def guarded(cancel_ev):
        if not job:
            try:
                return await execute(cancel_ev)
            finally:
                if interject_watch:
                    await notify_watch(room_id)
        def cursor():
            return store.get_agent_states(room_id)[job["agent"]]["cursor_msg_id"]

        previous = cursor()
        try:
            result = await execute(cancel_ev)
        except BaseException:
            store.watch_action(room_id, job["token"], "paused", "恢复失败，请核对实验结果")
            raise
        else:
            # The orchestrator also returns normally on cancellation, timeout or standby.
            if previous == cursor():
                store.watch_action(room_id, job["token"], "paused", "未收到有效回复，请检查后恢复")
            else:
                store.finish_watch(job["token"])
            return result
        finally:
            await notify_watch(room_id)

    runner.start(room_id, guarded)


async def notify_watch(room_id):
    await ws_manager.broadcast({"type": "room_updated", "room_id": room_id,
                                "data": {"room": store.get_room(room_id), "watch": store.get_watch(room_id)}})


def wake(job, code, event: WatchEvent | None = None):
    room_id = job["room_id"]
    ev = event or WatchEvent(kind="exit", terminal=True, exit_code=code)
    body = ContinueRoomReq(
        message=format_wake_message(job, ev),
        first_speaker=job["agent"],
        allow_edits=bool(job["allow_edits"]),
        claude_policy=job["policy"],
    )
    start_turn(store.get_room(room_id), body, job)


watcher = Watcher(store, runner, wake, notify_watch)


@app.post("/api/rooms/{room_id}/watch/{token}/{action}")
async def watch_control(room_id: str, token: str, action: str):
    job = store.get_watch(room_id)
    if not job or job["token"] != token or runner.is_running(room_id):
        raise HTTPException(409, "任务状态已改变，请刷新")
    choices = {
        ("waiting", "pause"): ("paused", "已暂停自动恢复"),
        ("paused", "resume"): ("waiting", "准备重新检查"),
        ("waiting", "check"): ("waiting", "准备立即检查"),
        ("paused", "cancel"): ("cancel", ""),
        ("waiting", "cancel"): ("cancel", ""),
    }
    update = choices.get((job["phase"], action))
    if not update or not store.change_watch(job, *update):
        raise HTTPException(409, "等待状态已改变")
    if action == "cancel":
        cancel_msg = store.add_message(
            room_id,
            sender="system",
            content=f"已手动取消后台任务 {job['host']} / {job['token']} 的自动监控（外部任务继续运行；如需重新接管可使用 `[WAIT {job['host']} {job['token']}]`）。",
            meta={"watch_cancelled": True},
        )
        await ws_manager.broadcast({"type": "message", "room_id": room_id, "data": {"message": cancel_msg}})
    await notify_watch(room_id)
    return {"ok": True}


@app.post("/api/rooms/{room_id}/stop")
async def api_stop_room(room_id: str) -> dict[str, Any]:
    job = store.get_watch(room_id)
    stopped = runner.stop(room_id)
    if job and job["phase"] == "waiting":
        stopped = store.change_watch(job, "paused", "已暂停自动恢复") or stopped
        await notify_watch(room_id)
    return {"ok": True, "room_id": room_id, "stopping": stopped}


@app.post("/internal/event")
async def internal_event(payload: dict[str, Any]) -> dict[str, Any]:
    await ws_manager.broadcast(payload)
    return {"ok": True}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws_manager.connect(ws)
    try:
        await ws.send_json({"type": "hello", "agents": _public_agents()})
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        await ws_manager.disconnect(ws)
    except Exception:
        await ws_manager.disconnect(ws)


if ASSETS_DIR.exists():
    app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")


@app.get("/styles.css")
async def serve_css() -> FileResponse:
    return FileResponse(WEB_DIR / "styles.css", media_type="text/css")


# ── Shared Documents & Cross-AI Skill Library API ───────────────────────


@app.get("/api/shared-docs")
async def api_list_shared_docs(scope: str = "all", room_id: str = "") -> dict[str, Any]:
    docs = store.list_shared_docs(scope=scope, room_id=room_id)
    return {"docs": docs}


@app.post("/api/shared-docs")
async def api_create_shared_doc(req: Request) -> dict[str, Any]:
    body = await req.json()
    try:
        doc = store.create_shared_doc(
            scope=str(body.get("scope") or "room"),
            room_id=str(body.get("room_id") or ""),
            name=str(body.get("name") or ""),
            description=str(body.get("description") or ""),
            mode=str(body.get("mode") or "skill"),
            content=str(body.get("content") or ""),
            slug=(str(body["slug"]) if body.get("slug") else None),
            source_agent=str(body.get("source_agent") or ""),
            source_path=str(body.get("source_path") or ""),
            updated_by=str(body.get("updated_by") or "human"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"doc": doc}


@app.put("/api/shared-docs/{doc_id}")
async def api_update_shared_doc(doc_id: str, req: Request) -> dict[str, Any]:
    body = await req.json()
    doc = store.update_shared_doc(
        doc_id,
        name=body.get("name"),
        description=body.get("description"),
        mode=body.get("mode"),
        content=body.get("content"),
        updated_by=str(body.get("updated_by") or "human"),
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Shared doc not found")
    return {"doc": doc}


@app.delete("/api/shared-docs/{doc_id}")
async def api_delete_shared_doc(doc_id: str) -> dict[str, Any]:
    ok = store.delete_shared_doc(doc_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Shared doc not found")
    return {"ok": True}


@app.get("/api/shared-docs/{doc_id}/versions")
async def api_list_shared_doc_versions(doc_id: str) -> dict[str, Any]:
    if not store.get_shared_doc(doc_id):
        raise HTTPException(status_code=404, detail="Shared doc not found")
    return {"versions": store.list_shared_doc_versions(doc_id)}


@app.post("/api/shared-docs/{doc_id}/restore/{revision}")
async def api_restore_shared_doc(doc_id: str, revision: int) -> dict[str, Any]:
    doc = store.restore_shared_doc_version(doc_id, revision)
    if not doc:
        raise HTTPException(status_code=404, detail="Version not found")
    return {"doc": doc}


@app.get("/api/local-skills")
async def api_discover_local_skills() -> dict[str, Any]:
    from hub.docs import discover_local_skills
    skills = await asyncio.to_thread(discover_local_skills)
    return {"skills": skills}


@app.post("/api/local-skills/import")
async def api_import_local_skill(req: Request) -> dict[str, Any]:
    from hub.docs import discover_local_skills
    body = await req.json()
    skill_id = str(body.get("skill_id") or "").strip()
    scope = str(body.get("scope") or "global")
    room_id = str(body.get("room_id") or "")
    mode = str(body.get("mode") or "skill")
    skills = await asyncio.to_thread(discover_local_skills)
    target = next((s for s in skills if s["id"] == skill_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Local skill not found")
    doc = store.create_shared_doc(
        scope=scope,
        room_id=room_id,
        name=target["name"],
        description=target["description"],
        mode=mode,
        content=target["content"],
        slug=target["slug"],
        source_agent=target["source_agent"],
        source_path=target["path"],
        updated_by=f"import:{target['source_agent']}",
    )
    return {"doc": doc}


@app.get("/app.js")
async def serve_js() -> FileResponse:
    return FileResponse(WEB_DIR / "app.js", media_type="application/javascript")


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html", media_type="text/html")
