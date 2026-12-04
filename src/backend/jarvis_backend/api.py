"""HTTP + WebSocket API consumed by the desktop UI. Listens on 127.0.0.1 only and requires a session token."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from . import __version__, system_info
from .brain import ChatRequest, ChatService
from .providers import PROVIDER_IDS, ProviderError, build_provider
from .secrets_store import KNOWN_SECRETS, SecretStore, SecretStoreError
from .settings import SettingsStore
from .storage import Storage
from .brain.actions import PlanError
from .brain.agent import AgentService
from .brain.automation import AutomationService
from .dev import DevError, DevService
from .plugins import PluginError, PluginService
from .smarthome import HomeError, SmartHome, bluetooth_set, bluetooth_status
from .internet import InternetError, InternetService
from .license import LicenseError, LicenseService
from .cipherion import CipherionError, CipherionService
from .updater import UpdateError, Updater
from .memory import MemoryError_, MemoryStore, OllamaEmbedder
from .watch import WindowWatch
from .tools import TOOL_NAMES, ToolError, ToolExecutor
from .vision import VisionError, VisionService
from .voice import routes as voice_routes
from .voice.service import VoiceService

log = logging.getLogger("jarvis.api")

ALLOWED_ORIGINS = [
    "http://tauri.localhost",
    "https://tauri.localhost",
    "tauri://localhost",
    "http://localhost:1420",
    "http://127.0.0.1:1420",
]


class SecretValue(BaseModel):
    value: str = Field(min_length=1, max_length=4096)


class TitleUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class WipeRequest(BaseModel):
    confirm: str


class VisionAsk(BaseModel):
    question: str = Field("", max_length=2000)
    shot_id: str | None = None


class WebQuery(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    mode: str = "summary"
    sources: int = Field(4, ge=2, le=6)


class AgentGoal(BaseModel):
    goal: str = Field(min_length=1, max_length=2000)


class AutomationCreate(BaseModel):
    description: str = Field(min_length=1, max_length=2000)
    name: str = Field("", max_length=80)
    phrases: list[str] = Field(default_factory=list)
    schedule: dict[str, Any] | None = None


class MemoryText(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class AppState:
    def __init__(self, data_dir: Path, token: str, provider_factory=None,
                 on_shutdown: Callable[[], None] | None = None, retry_delay: float = 1.0,
                 recognizer=None, synthesizer=None):
        self.data_dir = data_dir
        self.token = token
        self.settings = SettingsStore(data_dir)
        self.secrets = SecretStore(data_dir)
        self.storage = Storage(data_dir / "jarvis.db")
        self.provider_factory = provider_factory or build_provider
        self.license = LicenseService(data_dir, self.secrets, self.storage)
        self.updater = Updater(self.storage)
        self.memory = MemoryStore(data_dir / "memory.db", OllamaEmbedder(
            lambda: self.settings.get().providers.ollama.base_url, lambda: self.settings.get().memory.embed_model))
        self.vision = VisionService(self.settings, self.secrets, self.provider_factory)
        self.chat = ChatService(self.settings, self.secrets, self.storage, self.provider_factory, retry_delay,
                                vision=self.vision, memory=self.memory)
        self.agent = AgentService(data_dir, self.chat, self.storage)
        self.automation = AutomationService(data_dir, self.chat, self.storage)
        self.internet = InternetService(self.settings, self.chat)
        self.dev = DevService(data_dir, self.chat, self.storage)
        self.plugins = PluginService(data_dir, self.chat, self.storage)
        self.chat.plugins = self.plugins
        self.home = SmartHome(self.settings, self.secrets, self.storage)
        self.chat.home = self.home
        self.chat.internet = self.internet
        self.chat.agent = self.agent
        self.chat.automation = self.automation
        self.on_shutdown = on_shutdown
        self.voice = VoiceService(data_dir, self.settings, recognizer, synthesizer)
        self.cipherion = CipherionService(data_dir, self.settings, self.secrets, self.storage, self.chat, self.memory)
        self.chat.cipherion = self.cipherion
        self.license.external = self.cipherion.license_info
        self.watch = WindowWatch(
            data_dir / "watch.json", self.chat.operator, self.storage, self.cipherion,
            tools_enabled=lambda: self.settings.get().tools_enabled)
        self.chat.watch = self.watch


def _token_ok(expected: str, supplied: str | None) -> bool:
    return bool(supplied) and hmac.compare_digest(expected.encode(), supplied.encode())


def create_app(data_dir: Path, token: str, provider_factory=None,
               on_shutdown: Callable[[], None] | None = None, retry_delay: float = 1.0,
               recognizer=None, synthesizer=None) -> FastAPI:
    state = AppState(data_dir, token, provider_factory, on_shutdown, retry_delay, recognizer, synthesizer)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        state.storage.log("backend_started", version=__version__)
        state.automation.start_scheduler()
        state.home.start_background()
        state.cipherion.start()
        state.watch.start_background()
        yield
        state.watch.shutdown()
        state.cipherion.shutdown()
        state.home.shutdown()
        state.automation.shutdown()
        state.agent.cancel_all()
        state.chat.cancel_all()
        state.voice.downloads.cancel_all()
        state.voice.pack.cancel()
        state.voice.worker.shutdown()
        state.storage.close()
        state.memory.close()

    app = FastAPI(title="Cypher backend", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.jarvis = state
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["Content-Type"],
    )

    open_paths = ("/api/license", "/api/health", "/api/status", "/api/cipherion/link")

    def require_token(request: Request) -> None:
        header = request.headers.get("authorization", "")
        supplied = header[7:] if header.lower().startswith("bearer ") else None
        if not _token_ok(state.token, supplied):
            raise HTTPException(status_code=401, detail="unauthorized")
        path = request.url.path
        # Read-only data the interface needs to start (the lock screen is shown on top of it).
        boot_reads = ("/api/settings", "/api/providers", "/api/conversations", "/api/cipherion")
        if path.startswith(open_paths) or (request.method == "GET" and path in boot_reads):
            return
        if not state.license.status()["activated"]:
            raise HTTPException(status_code=403, detail="Cypher не активирован: введите код доступа")
        if path.startswith("/api/admin") and not state.license.is_admin():
            raise HTTPException(status_code=403, detail="Только для администратора")

    @app.exception_handler(ProviderError)
    async def _provider_error(_request: Request, exc: ProviderError):
        return JSONResponse(status_code=502, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(CipherionError)
    async def _cipherion_error(_request: Request, exc: CipherionError):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(VisionError)
    async def _vision_error(_request: Request, exc: VisionError):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(UpdateError)
    async def _update_error(_request: Request, exc: UpdateError):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(LicenseError)
    async def _license_error(_request: Request, exc: LicenseError):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(HomeError)
    async def _home_error(_request: Request, exc: HomeError):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(PluginError)
    async def _plugin_error(_request: Request, exc: PluginError):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(DevError)
    async def _dev_error(_request: Request, exc: DevError):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(InternetError)
    async def _internet_error(_request: Request, exc: InternetError):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(PlanError)
    async def _plan_error(_request: Request, exc: PlanError):
        return JSONResponse(status_code=400, content={"code": "plan", "message": str(exc)})

    @app.exception_handler(KeyError)
    async def _not_found(_request: Request, exc: KeyError):
        return JSONResponse(status_code=404, content={"code": "not_found", "message": "Не найдено"})

    @app.exception_handler(MemoryError_)
    async def _memory_error(_request: Request, exc: MemoryError_):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.exception_handler(SecretStoreError)
    async def _secret_error(_request: Request, exc: SecretStoreError):
        return JSONResponse(status_code=500, content={"code": "secret_store", "message": str(exc)})

    auth = [Depends(require_token)]
    voice_routes.register(app, state.voice, auth, state.storage.log)

    # Health / status ---------------------------------------------------------------------

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/status", dependencies=auth)
    async def status() -> dict[str, Any]:
        return {
            "version": __version__,
            "active_requests": state.chat.active_requests,
            "secret_protection": state.secrets.protection,
            "data_dir": str(state.data_dir),
        }

    @app.get("/api/system", dependencies=auth)
    async def system() -> dict[str, Any]:
        return await asyncio.to_thread(system_info.snapshot)

    # Settings ----------------------------------------------------------------------------

    @app.get("/api/settings", dependencies=auth)
    async def get_settings() -> dict[str, Any]:
        return state.settings.get().model_dump()

    @app.patch("/api/settings", dependencies=auth)
    async def patch_settings(patch: dict[str, Any]) -> dict[str, Any]:
        before = state.settings.get()
        try:
            after = state.settings.update(patch)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=json.loads(exc.json(include_url=False))) from exc
        changed = sorted(k for k in patch if getattr(before, k, None) != getattr(after, k, None))
        if changed:
            state.storage.log("settings_changed", keys=changed, active_provider=after.active_provider,
                              cloud_consent=after.cloud_consent, microphone=after.voice.enabled)
        return after.model_dump()

    @app.post("/api/settings/reset", dependencies=auth)
    async def reset_settings() -> dict[str, Any]:
        state.storage.log("settings_reset")
        return state.settings.reset().model_dump()

    # Secrets (values are write-only) ------------------------------------------------------

    def _check_secret_name(name: str) -> None:
        if name not in KNOWN_SECRETS:
            raise HTTPException(status_code=404, detail="unknown secret")

    @app.get("/api/secrets", dependencies=auth)
    async def secrets_status() -> dict[str, Any]:
        return {"protection": state.secrets.protection, "secrets": state.secrets.status()}

    @app.put("/api/secrets/{name}", dependencies=auth)
    async def put_secret(name: str, body: SecretValue) -> dict[str, Any]:
        _check_secret_name(name)
        state.secrets.set(name, body.value)
        state.storage.log("secret_set", name=name)
        return state.secrets.status()[name]

    @app.delete("/api/secrets/{name}", dependencies=auth)
    async def delete_secret(name: str) -> dict[str, Any]:
        _check_secret_name(name)
        existed = state.secrets.delete(name)
        state.storage.log("secret_deleted", name=name)
        return {"deleted": existed}

    # Providers ---------------------------------------------------------------------------

    def _provider(provider_id: str):
        if provider_id not in PROVIDER_IDS:
            raise HTTPException(status_code=404, detail="unknown provider")
        return state.provider_factory(provider_id, state.settings.get(), state.secrets)

    @app.get("/api/providers", dependencies=auth)
    async def providers() -> list[dict[str, Any]]:
        settings = state.settings.get()
        out = []
        for provider_id in PROVIDER_IDS:
            provider = state.provider_factory(provider_id, settings, state.secrets)
            ok, missing = provider.configured()
            out.append({
                "id": provider_id, "label": provider.label, "model": provider.model, "configured": ok,
                "missing": missing, "is_local": provider.is_local, "active": settings.active_provider == provider_id,
            })
        return out

    @app.get("/api/providers/{provider_id}/models", dependencies=auth)
    async def provider_models(provider_id: str) -> dict[str, Any]:
        # Listing models sends only the API key, never conversation content, so no cloud consent is needed.
        provider = _provider(provider_id)
        return {"provider": provider_id, "models": await provider.list_models()}

    # Conversations -----------------------------------------------------------------------

    @app.get("/api/conversations", dependencies=auth)
    async def conversations() -> list[dict[str, Any]]:
        return state.storage.list_conversations()

    @app.post("/api/conversations", dependencies=auth)
    async def create_conversation() -> dict[str, Any]:
        return state.storage.create_conversation()

    @app.get("/api/conversations/{conversation_id}", dependencies=auth)
    async def conversation(conversation_id: str) -> dict[str, Any]:
        conv = state.storage.get_conversation(conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="conversation not found")
        return {**conv, "messages": state.storage.list_messages(conversation_id)}

    @app.patch("/api/conversations/{conversation_id}", dependencies=auth)
    async def rename(conversation_id: str, body: TitleUpdate) -> dict[str, Any]:
        if not state.storage.rename_conversation(conversation_id, body.title):
            raise HTTPException(status_code=404, detail="conversation not found")
        return state.storage.get_conversation(conversation_id) or {}

    @app.delete("/api/conversations/{conversation_id}", dependencies=auth)
    async def delete_conversation(conversation_id: str) -> dict[str, Any]:
        if not state.storage.delete_conversation(conversation_id):
            raise HTTPException(status_code=404, detail="conversation not found")
        state.storage.log("conversation_deleted", conversation_id=conversation_id)
        return {"deleted": True}

    @app.get("/api/search", dependencies=auth)
    async def search(q: str) -> list[dict[str, Any]]:
        if not q.strip():
            return []
        return state.storage.search_messages(q)

    @app.get("/api/audit", dependencies=auth)
    async def audit() -> list[dict[str, Any]]:
        return state.storage.list_log()

    # Tools (manual control panel) ----------------------------------------------------------

    tool_executor = ToolExecutor()

    @app.post("/api/tools/{name}", dependencies=auth)
    async def run_tool(name: str, args: dict[str, Any] | None = None) -> Any:
        if name not in TOOL_NAMES:
            raise HTTPException(404, {"code": "unknown_tool", "message": f"Unknown tool: {name}"})
        try:
            result = await asyncio.to_thread(tool_executor.run, name, args or {})
        except ToolError as exc:
            state.storage.log("tool_failed", name=name, error=str(exc))
            return JSONResponse(status_code=400, content={"code": "tool_failed", "message": str(exc)})
        state.storage.log("tool_manual", name=name, args=args or {})
        return {"result": result}

    # Vision ------------------------------------------------------------------------------

    @app.post("/api/vision/capture", dependencies=auth)
    async def vision_capture() -> dict[str, Any]:
        shot = await state.vision.capture()
        state.storage.log("vision_capture")
        return {"shot_id": shot.id, "width": shot.width, "height": shot.height, "image": shot.data_url()}

    @app.post("/api/vision/analyze", dependencies=auth)
    async def vision_analyze(body: VisionAsk) -> dict[str, Any]:
        result = await state.vision.describe(body.question, body.shot_id)
        state.storage.log("vision_analyze", provider=result["provider"], model=result["model"])
        shot = state.vision.last
        return {**result, "image": shot.data_url() if shot and not body.shot_id else None}

    @app.post("/api/vision/ocr", dependencies=auth)
    async def vision_ocr(body: VisionAsk) -> dict[str, Any]:
        result = await state.vision.read_text(body.shot_id)
        state.storage.log("vision_ocr", lines=result["lines"])
        shot = state.vision.last
        return {**result, "image": shot.data_url() if shot and not body.shot_id else None}

    # Memory ------------------------------------------------------------------------------

    @app.get("/api/memory", dependencies=auth)
    async def memory_list(q: str = "") -> dict[str, Any]:
        mode = await asyncio.to_thread(state.memory.search_mode)
        if q.strip():
            return {"items": await asyncio.to_thread(state.memory.search, q, 50), "query": q, **mode}
        return {"items": await asyncio.to_thread(state.memory.list), "query": "", **mode}

    @app.post("/api/memory", dependencies=auth)
    async def memory_add(body: MemoryText) -> dict[str, Any]:
        item = await asyncio.to_thread(state.memory.add, body.text, "user")
        state.storage.log("memory_added")
        return item

    @app.patch("/api/memory/{memory_id}", dependencies=auth)
    async def memory_update(memory_id: str, body: MemoryText) -> dict[str, Any]:
        item = await asyncio.to_thread(state.memory.update, memory_id, body.text)
        state.storage.log("memory_edited")
        return item

    @app.delete("/api/memory/{memory_id}", dependencies=auth)
    async def memory_delete(memory_id: str) -> dict[str, Any]:
        if not await asyncio.to_thread(state.memory.delete, memory_id):
            raise HTTPException(status_code=404, detail="Запись не найдена")
        state.storage.log("memory_deleted")
        return {"deleted": True}

    @app.delete("/api/memory", dependencies=auth)
    async def memory_clear(body: WipeRequest) -> dict[str, Any]:
        if body.confirm != "DELETE":
            raise HTTPException(status_code=400, detail="confirmation required")
        count = await asyncio.to_thread(state.memory.clear)
        state.storage.log("memory_cleared", count=count)
        return {"deleted": count}

    # Internet ----------------------------------------------------------------------------

    @app.post("/api/internet/search", dependencies=auth)
    async def internet_search(body: WebQuery) -> dict[str, Any]:
        state.storage.log("internet_search")
        return {"query": body.query, "results": await state.internet.search(body.query, 10)}

    @app.post("/api/internet/research", dependencies=auth)
    async def internet_research(body: WebQuery) -> dict[str, Any]:
        state.storage.log("internet_research", mode=body.mode)
        return await state.internet.research(body.query, body.mode, body.sources)

    # Access codes & admin (1.0) ----------------------------------------------------------

    # Cipherion messenger (1.0.7) ---------------------------------------------------------------

    @app.get("/api/cipherion", dependencies=auth)
    async def cipherion_status() -> dict[str, Any]:
        return state.cipherion.status()

    @app.post("/api/cipherion/link/start", dependencies=auth)
    async def cipherion_link_start() -> dict[str, Any]:
        return await state.cipherion.link_start()

    @app.post("/api/cipherion/link/poll", dependencies=auth)
    async def cipherion_link_poll() -> dict[str, Any]:
        result = await state.cipherion.link_poll()
        if result.get("status") == "linked":
            state.license.refresh()
        return result

    @app.post("/api/cipherion/unlink", dependencies=auth)
    async def cipherion_unlink() -> dict[str, Any]:
        result = await state.cipherion.unlink()
        state.license.refresh()
        return result

    @app.get("/api/cipherion/notifications", dependencies=auth)
    async def cipherion_notifications(after: int = 0) -> dict[str, Any]:
        return state.cipherion.notifications_after(after)

    @app.post("/api/cipherion/sync", dependencies=auth)
    async def cipherion_sync() -> dict[str, Any]:
        if not state.cipherion.linked:
            raise CipherionError("not_linked", "Cypher не подключён к Cipherion", 409)
        return await state.cipherion.sync_memory()

    @app.get("/api/license", dependencies=auth)
    async def license_status() -> dict[str, Any]:
        return state.license.status()

    @app.post("/api/license/activate", dependencies=auth)
    async def license_activate(body: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(state.license.activate, str(body.get("code") or ""))

    @app.post("/api/license/deactivate", dependencies=auth)
    async def license_deactivate() -> dict[str, Any]:
        return state.license.deactivate()

    @app.get("/api/admin/codes", dependencies=auth)
    async def admin_codes() -> list[dict[str, Any]]:
        return state.license.issued()

    @app.post("/api/admin/codes", dependencies=auth)
    async def admin_issue(body: dict[str, Any]) -> dict[str, Any]:
        days = body.get("days")
        return state.license.issue(str(body.get("label") or ""), int(days) if days else None)

    @app.delete("/api/admin/codes/{code_id}", dependencies=auth)
    async def admin_forget(code_id: str) -> dict[str, Any]:
        return {"deleted": state.license.forget_issued(code_id)}

    # Updates (1.0.2) ---------------------------------------------------------------------

    @app.get("/api/update/check", dependencies=auth)
    async def update_check(force: bool = False) -> dict[str, Any]:
        return Updater.public(await state.updater.check(force))

    @app.post("/api/update/install", dependencies=auth)
    async def update_install() -> dict[str, Any]:
        return await state.updater.install()

    @app.get("/api/update/status", dependencies=auth)
    async def update_status() -> dict[str, Any]:
        return state.updater.progress

    # Smart home (0.9) --------------------------------------------------------------------

    @app.get("/api/home", dependencies=auth)
    async def home_status() -> dict[str, Any]:
        return await state.home.status()

    @app.post("/api/home/config", dependencies=auth)
    async def home_config(body: dict[str, Any]) -> dict[str, Any]:
        return await state.home.configure(str(body.get("url") or ""), body.get("token") or None)

    @app.post("/api/home/control", dependencies=auth)
    async def home_control(body: dict[str, Any]) -> dict[str, Any]:
        value = body.get("value")
        result = await state.home.control(str(body.get("target") or ""), str(body.get("action") or ""),
                                          int(value) if value not in (None, "") else None, bool(body.get("confirmed")))
        return {"result": result, "entities": await state.home.entities(0)}

    @app.get("/api/home/bluetooth", dependencies=auth)
    async def home_bt() -> dict[str, Any]:
        return await asyncio.to_thread(bluetooth_status)

    @app.post("/api/home/bluetooth", dependencies=auth)
    async def home_bt_set(body: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(bluetooth_set, bool(body.get("on")))
        return {"result": result, **(await asyncio.to_thread(bluetooth_status))}

    # Plugins (0.8) -----------------------------------------------------------------------

    @app.get("/api/plugins", dependencies=auth)
    async def plugins_list() -> dict[str, Any]:
        return state.plugins.list()

    @app.post("/api/plugins/preview", dependencies=auth)
    async def plugins_preview(body: dict[str, Any]) -> dict[str, Any]:
        return state.plugins.preview(body.get("manifest"))

    @app.post("/api/plugins/install", dependencies=auth)
    async def plugins_install(body: dict[str, Any]) -> dict[str, Any]:
        return state.plugins.install(body.get("manifest"), body.get("catalog_id"))

    @app.patch("/api/plugins/{pid}", dependencies=auth)
    async def plugins_toggle(pid: str, body: dict[str, Any]) -> dict[str, Any]:
        return state.plugins.set_enabled(pid, bool(body.get("enabled")))

    @app.delete("/api/plugins/{pid}", dependencies=auth)
    async def plugins_remove(pid: str) -> dict[str, Any]:
        return {"deleted": state.plugins.remove(pid)}

    @app.post("/api/plugins/{pid}/run", dependencies=auth)
    async def plugins_run(pid: str, body: dict[str, Any]) -> dict[str, Any]:
        return await state.plugins.run(pid, int(body.get("index", 0)))

    # Developer (0.7) ---------------------------------------------------------------------

    dev = state.dev

    @app.get("/api/dev/projects", dependencies=auth)
    async def dev_projects() -> list[dict[str, Any]]:
        return dev.list()

    @app.post("/api/dev/projects", dependencies=auth)
    async def dev_add(body: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(dev.add, str(body.get("path") or ""), str(body.get("name") or ""))

    @app.patch("/api/dev/projects/{pid}", dependencies=auth)
    async def dev_update(pid: str, body: dict[str, Any]) -> dict[str, Any]:
        return dev.update(pid, body)

    @app.delete("/api/dev/projects/{pid}", dependencies=auth)
    async def dev_remove(pid: str) -> dict[str, Any]:
        return {"deleted": dev.remove(pid)}

    @app.get("/api/dev/projects/{pid}/tree", dependencies=auth)
    async def dev_tree(pid: str) -> dict[str, Any]:
        return await asyncio.to_thread(dev.tree, pid)

    @app.get("/api/dev/projects/{pid}/file", dependencies=auth)
    async def dev_file(pid: str, path: str) -> dict[str, Any]:
        return await asyncio.to_thread(dev.read, pid, path)

    @app.get("/api/dev/projects/{pid}/search", dependencies=auth)
    async def dev_search(pid: str, q: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(dev.search, pid, q)

    @app.post("/api/dev/projects/{pid}/analyze", dependencies=auth)
    async def dev_analyze(pid: str, body: dict[str, Any]) -> dict[str, Any]:
        return await dev.analyze(pid, str(body.get("question") or ""), [str(x) for x in body.get("paths") or []][:20])

    @app.post("/api/dev/projects/{pid}/propose", dependencies=auth)
    async def dev_propose(pid: str, body: dict[str, Any]) -> dict[str, Any]:
        return await dev.propose(pid, str(body.get("instruction") or ""), [str(x) for x in body.get("paths") or []])

    @app.post("/api/dev/proposals/{prop_id}/apply", dependencies=auth)
    async def dev_apply(prop_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(dev.apply, prop_id)

    @app.delete("/api/dev/proposals/{prop_id}", dependencies=auth)
    async def dev_discard(prop_id: str) -> dict[str, Any]:
        return {"discarded": dev.discard(prop_id)}

    @app.get("/api/dev/projects/{pid}/history", dependencies=auth)
    async def dev_history(pid: str) -> list[dict[str, Any]]:
        return dev.history(pid)

    @app.post("/api/dev/projects/{pid}/history/{cid}/rollback", dependencies=auth)
    async def dev_rollback(pid: str, cid: str) -> dict[str, Any]:
        return await asyncio.to_thread(dev.rollback, pid, cid)

    @app.post("/api/dev/projects/{pid}/tests", dependencies=auth)
    async def dev_tests(pid: str) -> dict[str, Any]:
        return await dev.run_tests(pid)

    @app.post("/api/dev/projects/{pid}/tests/stop", dependencies=auth)
    async def dev_tests_stop(pid: str) -> dict[str, Any]:
        return {"stopped": dev.stop_tests(pid)}

    @app.post("/api/dev/projects/{pid}/tests/explain", dependencies=auth)
    async def dev_tests_explain(pid: str, body: dict[str, Any]) -> dict[str, Any]:
        return await dev.explain_tests(pid, str(body.get("command") or ""), int(body.get("code") or 0),
                                       str(body.get("output") or "")[-20000:])

    @app.get("/api/dev/projects/{pid}/git", dependencies=auth)
    async def dev_git(pid: str) -> dict[str, Any]:
        return await asyncio.to_thread(dev.git_info, pid)

    @app.get("/api/dev/projects/{pid}/git/diff", dependencies=auth)
    async def dev_git_diff(pid: str) -> dict[str, Any]:
        return await asyncio.to_thread(dev.git_diff, pid)

    @app.post("/api/dev/projects/{pid}/git/commit", dependencies=auth)
    async def dev_git_commit(pid: str, body: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(dev.git_commit, pid, str(body.get("message") or ""))

    # Agent Mode --------------------------------------------------------------------------

    @app.get("/api/agent/tasks", dependencies=auth)
    async def agent_tasks() -> list[dict[str, Any]]:
        return state.agent.list()

    @app.post("/api/agent/tasks", dependencies=auth)
    async def agent_start(body: AgentGoal) -> dict[str, Any]:
        return state.agent.start(body.goal)

    @app.get("/api/agent/tasks/{task_id}", dependencies=auth)
    async def agent_task(task_id: str) -> dict[str, Any]:
        task = state.agent.get(task_id)
        if task is None:
            raise KeyError(task_id)
        return task

    @app.post("/api/agent/tasks/{task_id}/{op}", dependencies=auth)
    async def agent_op(task_id: str, op: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if op == "pause":
            return state.agent.pause(task_id)
        if op == "resume":
            return state.agent.resume(task_id)
        if op == "cancel":
            return state.agent.cancel(task_id)
        if op == "decision":
            return state.agent.decide(task_id, bool((body or {}).get("approve")))
        raise HTTPException(status_code=404, detail="unknown operation")

    @app.delete("/api/agent/tasks/{task_id}", dependencies=auth)
    async def agent_delete(task_id: str) -> dict[str, Any]:
        return {"deleted": state.agent.delete(task_id)}

    # Automation --------------------------------------------------------------------------

    @app.get("/api/automations", dependencies=auth)
    async def automations() -> list[dict[str, Any]]:
        return state.automation.list()

    @app.post("/api/automations", dependencies=auth)
    async def automation_create(body: AutomationCreate) -> dict[str, Any]:
        return await state.automation.create(body.description, body.name, body.phrases, body.schedule)

    @app.patch("/api/automations/{sid}", dependencies=auth)
    async def automation_update(sid: str, patch: dict[str, Any]) -> dict[str, Any]:
        return state.automation.update(sid, patch)

    @app.delete("/api/automations/{sid}", dependencies=auth)
    async def automation_delete(sid: str) -> dict[str, Any]:
        return {"deleted": state.automation.delete(sid)}

    @app.post("/api/automations/{sid}/run", dependencies=auth)
    async def automation_run(sid: str) -> dict[str, Any]:
        return state.automation.start(sid, "manual")

    @app.post("/api/automations/{sid}/stop", dependencies=auth)
    async def automation_stop(sid: str) -> dict[str, Any]:
        return state.automation.stop(sid)

    # Control -----------------------------------------------------------------------------

    @app.post("/api/control/stop", dependencies=auth)
    async def emergency_stop() -> dict[str, Any]:
        cancelled = state.chat.cancel_all()
        state.agent.cancel_all()
        for item in state.automation.list():
            if item["running"]:
                state.automation.stop(item["id"])
        state.storage.log("emergency_stop", cancelled=cancelled)
        return {"cancelled": cancelled}

    @app.post("/api/control/shutdown", dependencies=auth)
    async def shutdown() -> dict[str, Any]:
        state.chat.cancel_all()
        if state.on_shutdown:
            asyncio.get_running_loop().call_later(0.2, state.on_shutdown)
        return {"shutting_down": True}

    @app.delete("/api/data", dependencies=auth)
    async def wipe(body: WipeRequest) -> dict[str, Any]:
        if body.confirm != "DELETE":
            raise HTTPException(status_code=400, detail="confirmation required")
        state.chat.cancel_all()
        state.storage.wipe()
        state.memory.clear()
        state.secrets.wipe()
        state.settings.reset()
        return {"wiped": True}

    # Streaming chat ----------------------------------------------------------------------

    @app.websocket("/api/ws")
    async def ws(websocket: WebSocket) -> None:
        origin = websocket.headers.get("origin")
        if origin and origin not in ALLOWED_ORIGINS:
            await websocket.close(code=4403)
            return
        if not _token_ok(state.token, websocket.query_params.get("token")):
            await websocket.close(code=4401)
            return
        if not state.license.status()["activated"]:
            await websocket.close(code=4403)
            return
        await websocket.accept()
        send_lock = asyncio.Lock()
        mine: set[str] = set()

        async def emit(event: dict[str, Any]) -> None:
            async with send_lock:
                try:
                    await websocket.send_json(event)
                except (WebSocketDisconnect, RuntimeError):
                    pass

        await emit({"type": "hello", "version": __version__})
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    await emit({"type": "error", "code": "bad_json", "message": "Invalid JSON"})
                    continue
                kind = msg.get("type")
                request_id = str(msg.get("request_id") or "")[:64]
                if kind == "ping":
                    await emit({"type": "pong"})
                elif kind == "chat":
                    if not request_id:
                        await emit({"type": "error", "code": "bad_request", "message": "request_id required"})
                        continue
                    images = msg.get("images") or []
                    if not isinstance(images, list) or not all(isinstance(i, str) for i in images):
                        images = []
                    try:
                        state.chat.start(ChatRequest(request_id, str(msg.get("text") or ""),
                                                     msg.get("conversation_id") or None,
                                                     voice=bool(msg.get("voice")),
                                                     images=tuple(images[:4])), emit)
                        mine.add(request_id)
                    except ValueError:
                        await emit({"type": "error", "request_id": request_id, "code": "duplicate",
                                    "message": "Duplicate request_id"})
                elif kind == "cancel":
                    state.chat.cancel(request_id)
                else:
                    await emit({"type": "error", "code": "unknown_type", "message": f"Unknown type {kind!r}"})
        except WebSocketDisconnect:
            pass
        finally:
            for request_id in mine:
                state.chat.cancel(request_id)

    return app
