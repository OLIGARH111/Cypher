"""Catalog of downloadable speech models. Models are fetched on demand, never bundled."""

from __future__ import annotations

from dataclasses import dataclass

SOURCES = {
    "huggingface": "https://huggingface.co",
    # Public mirror of Hugging Face, useful where huggingface.co is blocked or slow.
    "hf-mirror": "https://hf-mirror.com",
}


@dataclass(frozen=True)
class ModelSpec:
    kind: str  # "stt" | "tts"
    id: str
    label: str
    repo: str
    files: tuple[str, ...]
    size_mb: int
    lang: str | None = None

    def urls(self, base: str) -> list[tuple[str, str]]:
        """(url, local file name) pairs."""
        return [(f"{base}/{self.repo}/resolve/main/{path}", path.rsplit("/", 1)[-1]) for path in self.files]


def _whisper(size: str, mb: int, label: str) -> ModelSpec:
    return ModelSpec("stt", size, label, f"Systran/faster-whisper-{size}",
                     ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"), mb)


def _piper(voice_id: str, label: str, mb: int) -> ModelSpec:
    locale, name, quality = voice_id.split("-")
    lang = locale.split("_")[0]
    base = f"{lang}/{locale}/{name}/{quality}/{voice_id}"
    return ModelSpec("tts", voice_id, label, "rhasspy/piper-voices", (f"{base}.onnx", f"{base}.onnx.json"), mb, lang)


STT_MODELS = {
    m.id: m
    for m in (
        _whisper("tiny", 75, "Whisper Tiny — самая быстрая, низкая точность"),
        _whisper("base", 145, "Whisper Base — быстрая"),
        _whisper("small", 485, "Whisper Small — рекомендуемая для русского"),
        _whisper("medium", 1530, "Whisper Medium — точная, нужен мощный процессор"),
    )
}

TTS_VOICES = {
    v.id: v
    for v in (
        _piper("ru_RU-dmitri-medium", "Дмитрий (русский, мужской)", 63),
        _piper("ru_RU-denis-medium", "Денис (русский, мужской)", 63),
        _piper("ru_RU-ruslan-medium", "Руслан (русский, мужской)", 63),
        _piper("en_GB-alan-medium", "Alan (British English, male)", 63),
        _piper("en_US-ryan-medium", "Ryan (American English, male)", 63),
    )
}


def find(kind: str, model_id: str) -> ModelSpec | None:
    table = STT_MODELS if kind == "stt" else TTS_VOICES if kind == "tts" else {}
    return table.get(model_id)
