"""JARVIS Vision (0.4): on-request screen analysis and text recognition.

* The screen is captured only when the user asks (button, chat or voice command); nothing is stored on disk
  except a temporary file for OCR that is deleted right away.
* Text recognition uses the OCR engine built into Windows 10/11 (offline, Russian and English).
* Questions about the screen go to a vision-capable model of the selected provider. Cloud providers are used
  only when the user allowed cloud processing in the settings.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass

from ..providers import ChatMessage, ProviderError, build_provider
from ..secrets_store import SecretStore
from ..settings import SettingsStore
from .capture import CaptureError, capture_screen

log = logging.getLogger("jarvis.vision")

# Groq retired Llama 4 Scout (the only image model it had) on 17 July 2026; Qwen3.6 27B replaced it.
# The list is tried in order when a model turns out to be missing.
DEFAULT_VISION_MODELS = {
    "groq": "qwen/qwen3.6-27b",
}
FALLBACK_VISION_MODELS = {
    "groq": ["qwen/qwen3.6-27b", "qwen/qwen3.8-27b"],
}
# Image models that no longer exist: a saved choice of one of them is treated as "default".
RETIRED_VISION_MODELS = {
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "llama-3.2-90b-vision-preview",
    "llama-3.2-11b-vision-preview",
}
# Groq accepts base64 images up to 4 MB per request; stay well below it.
MAX_IMAGE_B64 = 3_500_000
MAX_PHOTOS = 4

PHOTO_PROMPT_RU = """Пользователь прислал фото (одно или несколько). Внимательно рассмотри их.
Если на фото задание — домашнее задание, задача, пример, уравнение, тест, упражнение по любому предмету:
1. Кратко перепиши условие (что дано и что нужно найти/сделать), чтобы было видно, что ты правильно его прочитал.
2. Реши задание полностью, по шагам, с понятными объяснениями — так, чтобы школьник мог разобраться и повторить.
3. Обязательно проверь вычисления и в конце дай чёткий ответ отдельной строкой: «Ответ: …».
Если заданий несколько — реши каждое по порядку, с номерами как на фото.
Формулы пиши простым текстом (x^2, √, дроби через /), без LaTeX.
Если на фото не задание — просто ответь на вопрос пользователя по тому, что видно.
Если часть текста не разобрать — скажи, что именно не видно, и реши то, что можно прочитать. Ничего не выдумывай."""

PHOTO_PROMPT_EN = """The user sent one or more photos. Look at them carefully.
If a photo shows a task — homework, a problem, an equation, a test, an exercise in any subject:
1. Briefly restate the task so it is clear you read it correctly.
2. Solve it completely, step by step, with clear explanations a student can follow.
3. Double-check the calculations and finish with a separate line: "Answer: …".
If there are several tasks, solve each one in order, numbered as on the photo.
Write formulas as plain text (x^2, √, a/b), no LaTeX.
If the photo is not a task, just answer the user's question about what is visible.
If part of the text is unreadable, say what exactly cannot be read and solve what can be read. Never make things up."""

_DATA_URL = re.compile(r"^data:image/(png|jpeg|jpg|webp|gif);base64,([A-Za-z0-9+/=\s]+)$")

PROMPT_RU = ("Это снимок экрана компьютера пользователя (Windows). Ответь на вопрос пользователя по этому снимку. "
             "Опиши только то, что действительно видно; если что-то не разобрать — так и скажи. "
             "Отвечай по-русски, кратко и по делу.\n\nВопрос: {q}")
PROMPT_EN = ("This is a screenshot of the user's Windows screen. Answer the user's question about it. "
             "Describe only what is actually visible; say so if something is unreadable. Be concise.\n\nQuestion: {q}")
DEFAULT_QUESTION_RU = "Что сейчас на экране? Опиши главное: какие окна и программы открыты, что в них происходит."

_OCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$type) {
  $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
  $null = $task.Wait(-1)
  $task.Result
}
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:JARVIS_OCR_FILE)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = $null
try {
  $null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]
  $lang = New-Object Windows.Globalization.Language('ru')
  if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang) }
} catch { $engine = $null }
if ($engine -eq $null) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if ($engine -eq $null) { Write-Output '__NO_OCR_LANGUAGE__'; exit 0 }
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$stream.Dispose()
foreach ($line in $result.Lines) { Write-Output $line.Text }
"""


class VisionError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class Shot:
    id: str
    png: bytes
    width: int
    height: int
    taken_at: float

    def data_url(self) -> str:
        return "data:image/png;base64," + base64.b64encode(self.png).decode()


class VisionService:
    def __init__(self, settings: SettingsStore, secrets: SecretStore, provider_factory=build_provider):
        self._settings = settings
        self._secrets = secrets
        self._factory = provider_factory
        self.last: Shot | None = None
        self._lock = asyncio.Lock()

    # Capture --------------------------------------------------------------------------------

    async def capture(self, max_width: int | None = 1600) -> Shot:
        try:
            png, w, h = await asyncio.to_thread(capture_screen, max_width, True)
        except CaptureError as exc:
            raise VisionError("capture_failed", str(exc), 500) from exc
        except Exception as exc:  # noqa: BLE001
            log.warning("capture failed: %s", exc, exc_info=True)
            raise VisionError("capture_failed", f"Не удалось сделать снимок экрана: {exc}", 500) from exc
        self.last = Shot(uuid.uuid4().hex, png, w, h, time.time())
        return self.last

    def _shot(self, shot_id: str | None) -> Shot | None:
        if shot_id and self.last and self.last.id == shot_id:
            return self.last
        return None

    # OCR ------------------------------------------------------------------------------------

    async def read_text(self, shot_id: str | None = None) -> dict:
        shot = self._shot(shot_id) or await self.capture(max_width=None)
        if sys.platform != "win32":
            raise VisionError("ocr_unavailable", "Распознавание текста работает только в Windows 10/11", 501)
        text = await asyncio.to_thread(self._ocr_png, shot.png)
        return {"text": text, "lines": len([ln for ln in text.splitlines() if ln.strip()]), "shot_id": shot.id}

    @staticmethod
    def _ocr_png(png: bytes) -> str:
        fd, path = tempfile.mkstemp(prefix="jarvis-ocr-", suffix=".png")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(png)
            env = dict(os.environ, JARVIS_OCR_FILE=path)
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _OCR_SCRIPT],
                capture_output=True, timeout=60, env=env, creationflags=0x08000000)
        except subprocess.TimeoutExpired as exc:
            raise VisionError("ocr_failed", "Распознавание текста заняло слишком много времени", 500) from exc
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        out = proc.stdout.decode("utf-8", "replace").strip()
        if "__NO_OCR_LANGUAGE__" in out:
            raise VisionError("ocr_language", "В Windows не установлен язык распознавания текста. Добавьте русский язык "
                                              "в «Параметры → Время и язык → Язык».", 409)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            log.warning("ocr failed: %s", err[-5:])
            raise VisionError("ocr_failed", "Не удалось распознать текст: " + (err[-1] if err else "ошибка PowerShell"), 500)
        return out

    # Model analysis ----------------------------------------------------------------------------

    def _models(self) -> tuple[str, list[str | None]]:
        """Provider id and the image models to try, best first."""
        settings = self._settings.get()
        vision = settings.vision
        provider_id = settings.active_provider if vision.provider == "active" else vision.provider
        chosen = vision.model.strip()
        if chosen in RETIRED_VISION_MODELS:
            chosen = ""
        models: list[str | None] = []
        if chosen:
            models.append(chosen)
        models += [m for m in FALLBACK_VISION_MODELS.get(provider_id, []) if m not in models]
        if not models:
            models.append(DEFAULT_VISION_MODELS.get(provider_id))  # None → the provider's chat model
        return provider_id, models

    def _provider(self, model: str | None = None):
        settings = self._settings.get()
        provider_id, models = self._models()
        model = model or models[0]
        try:
            provider = self._factory(provider_id, settings, self._secrets, model=model)
        except TypeError:  # factories in tests may not accept model=
            provider = self._factory(provider_id, settings, self._secrets)
        ok, missing = provider.configured()
        if not ok:
            hint = ("укажите модель с поддержкой изображений в разделе Vision" if missing == "model" else
                    "добавьте ключ API и адрес в «Настройки → ИИ» или выберите другого провайдера в разделе Vision")
            raise VisionError("not_configured", f"{provider.label}: не настроено ({missing}) — {hint}.", 409)
        if not provider.is_local and not settings.cloud_consent:
            raise VisionError("consent_required", f"{provider.label} — облачный провайдер. Чтобы отправить снимок "
                                                  "экрана, разрешите облачную обработку в настройках или выберите "
                                                  "локальную модель (например, Ollama с llama3.2-vision).", 403)
        return provider, settings

    async def describe(self, question: str = "", shot_id: str | None = None) -> dict:
        async with self._lock:
            provider, settings = self._provider()
            shot = self._shot(shot_id) or await self.capture()
            if len(shot.png) * 4 // 3 > MAX_IMAGE_B64:
                shot = await self.capture(max_width=1280)
            if len(shot.png) * 4 // 3 > MAX_IMAGE_B64:
                shot = await self.capture(max_width=1024)
            english = settings.language == "en"
            q = question.strip() or ("What is on the screen right now?" if english else DEFAULT_QUESTION_RU)
            prompt = (PROMPT_EN if english else PROMPT_RU).format(q=q)
            b64 = base64.b64encode(shot.png).decode()
            if provider.id == "ollama":
                message = {"role": "user", "content": prompt, "images": [b64]}
            else:
                message = {"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
                ]}
            result = None
            _pid, models = self._models()
            for index, model in enumerate(models):
                if index:
                    provider, settings = self._provider(model)
                try:
                    result = await provider.complete_once([message], 0.2, 1024)
                    break
                except ProviderError as exc:
                    if exc.code == "model_not_found" and index + 1 < len(models):
                        log.warning("vision model %s is unavailable, trying %s", model, models[index + 1])
                        continue
                    raise VisionError(exc.code, exc.message + self._hint(exc), 502) from exc
            answer = (result.content or "").strip()
            if not answer:
                raise VisionError("empty", "Модель не вернула ответ по снимку экрана.", 502)
            return {"answer": answer, "provider": provider.id, "model": provider.model, "shot_id": shot.id}

    @staticmethod
    def _hint(exc: ProviderError) -> str:
        if exc.code in ("bad_response", "model_not_found"):
            return (" Возможно, модель не умеет работать с изображениями — в разделе Vision оставьте поле модели "
                    "пустым (Groq: qwen/qwen3.6-27b) или выберите vision-модель (Ollama: qwen2.5vl, llama3.2-vision).")
        return ""

    # Photos sent in the chat (1.0.9) ------------------------------------------------------------

    @staticmethod
    def check_photos(images: list[str]) -> list[tuple[str, str]]:
        """Validates data: URLs; returns (mime, base64) pairs."""
        if not images:
            raise VisionError("no_photo", "Нет фото", 400)
        if len(images) > MAX_PHOTOS:
            raise VisionError("too_many", f"Можно отправить не больше {MAX_PHOTOS} фото за раз", 400)
        out = []
        for image in images:
            m = _DATA_URL.match(str(image or "").strip())
            if not m:
                raise VisionError("bad_photo", "Это не изображение (поддерживаются JPEG, PNG, WebP)", 400)
            b64 = re.sub(r"\s+", "", m.group(2))
            if len(b64) > MAX_IMAGE_B64:
                raise VisionError("too_large", "Фото слишком большое — уменьшите его и отправьте снова", 413)
            out.append(("image/jpeg" if m.group(1) == "jpg" else "image/" + m.group(1), b64))
        return out

    async def solve_photos(self, question: str, images: list[str], history: list | None = None):
        """Streams an answer about photos: ("start", {provider, model}), then ("text", delta)…"""
        photos = self.check_photos(images)
        provider, settings = self._provider()
        english = settings.language == "en"
        system = (PHOTO_PROMPT_EN if english else PHOTO_PROMPT_RU)
        # keep the persona/context of the conversation (system prompt + earlier turns), text only
        messages: list = []
        if history:
            first = history[0]
            if getattr(first, "role", None) == "system":
                messages.append(ChatMessage("system", first.content + "\n\n" + system))
                messages += [m for m in history[1:][-8:]]
            else:
                messages.append(ChatMessage("system", system))
                messages += list(history)[-8:]
        else:
            messages.append(ChatMessage("system", system))
        q = question.strip()
        if provider.id == "ollama":
            messages.append({"role": "user", "content": q, "images": [b64 for _mime, b64 in photos]})
        else:
            content: list[dict] = [{"type": "text", "text": q}]
            content += [{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}} for mime, b64 in photos]
            messages.append({"role": "user", "content": content})
        _pid, models = self._models()
        for index, model in enumerate(models):
            if index:
                provider, settings = self._provider(model)
            started = False
            try:
                if hasattr(provider, "stream_round"):
                    # Thinking first gives noticeably more reliable solutions of maths and physics problems.
                    stream = provider.stream_chat(messages, 0.2, 4096, think=True)
                else:
                    stream = provider.stream_chat(messages, 0.2, 4096)
                async for delta in stream:
                    if not started:
                        started = True
                        yield ("start", {"provider": provider.id, "model": provider.model})
                    yield ("text", delta)
                if not started:
                    raise VisionError("empty", "Модель не вернула ответ по фото.", 502)
                return
            except ProviderError as exc:
                if not started and exc.code == "model_not_found" and index + 1 < len(models):
                    log.warning("vision model %s is unavailable, trying %s", model, models[index + 1])
                    continue
                raise VisionError(exc.code, exc.message + self._hint(exc), 502) from exc
