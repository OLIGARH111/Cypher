"""HTTP routes of the voice subsystem."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from .service import VoiceError, VoiceService

MAX_UPLOAD = 2 * 1024 * 1024  # ~60 s of 16 kHz mono PCM16


class SpeakBody(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    lang: str | None = None


class DownloadBody(BaseModel):
    kind: str
    id: str


def register(app: FastAPI, voice: VoiceService, auth: list, log_action) -> None:
    @app.exception_handler(VoiceError)
    async def _voice_error(_request: Request, exc: VoiceError):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})

    @app.get("/api/voice/status", dependencies=auth)
    async def status() -> dict[str, Any]:
        return voice.status()

    @app.post("/api/voice/download", dependencies=auth)
    async def download(body: DownloadBody) -> dict[str, Any]:
        log_action("voice_model_download", kind=body.kind, id=body.id)
        return voice.download(body.kind, body.id)

    @app.post("/api/voice/pack", dependencies=auth)
    async def install_pack() -> dict[str, Any]:
        log_action("voice_pack_install")
        progress = voice.install_pack()
        asyncio.get_running_loop().create_task(voice.on_pack_installed())
        return progress

    @app.delete("/api/voice/pack", dependencies=auth)
    async def remove_pack() -> dict[str, Any]:
        log_action("voice_pack_removed")
        voice.remove_pack()
        return {"removed": True}

    @app.delete("/api/voice/models/{kind}/{model_id}", dependencies=auth)
    async def remove(kind: str, model_id: str) -> dict[str, Any]:
        log_action("voice_model_removed", kind=kind, id=model_id)
        return {"removed": voice.remove(kind, model_id)}

    @app.post("/api/voice/transcribe", dependencies=auth)
    async def transcribe(request: Request, purpose: str = "command") -> dict[str, Any]:
        body = await request.body()
        if len(body) > MAX_UPLOAD:
            raise VoiceError("too_large", "Audio too large", 413)
        return await voice.transcribe(body, purpose)

    @app.post("/api/voice/speak", dependencies=auth)
    async def speak(body: SpeakBody) -> Response:
        return Response(content=await voice.speak(body.text, body.lang), media_type="audio/wav")
