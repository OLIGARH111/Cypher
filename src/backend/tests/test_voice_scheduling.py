import asyncio
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock

from jarvis_backend.settings import SettingsStore
from jarvis_backend.voice.service import VoiceService


class FakeSynthesizer:
    def synthesize(self, *args):
        return b"audio"


class VoiceSchedulingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.service = VoiceService(root, SettingsStore(root), synthesizer=FakeSynthesizer())
        self.service.downloads.installed = Mock(return_value=True)

    def tearDown(self):
        self.service.shutdown()
        self.directory.cleanup()

    async def test_speech_finishes_while_recognition_is_blocked(self):
        started = threading.Event()
        release = threading.Event()

        def recognition():
            started.set()
            release.wait(5)

        pending = asyncio.create_task(self.service.worker.run(recognition))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            audio = await asyncio.wait_for(self.service.speak("Привет", "ru"), 2)
            self.assertEqual(audio, b"audio")
            self.assertFalse(pending.done())
        finally:
            release.set()
            await pending

    async def test_pack_install_restarts_both_workers(self):
        self.service.pack.wait = AsyncMock()
        self.service.worker.shutdown = Mock()
        self.service.speech_worker.shutdown = Mock()
        await self.service.on_pack_installed()
        self.service.worker.shutdown.assert_called_once()
        self.service.speech_worker.shutdown.assert_called_once()

    async def test_voice_removal_releases_synthesis_worker(self):
        self.service.downloads.remove = Mock(return_value=True)
        self.service.speech_worker.shutdown = Mock()
        self.service.worker.shutdown = Mock()
        voice_id = self.service.settings.get().voice.piper_voice_ru
        self.assertTrue(self.service.remove("tts", voice_id))
        self.service.speech_worker.shutdown.assert_called_once()
        self.service.worker.shutdown.assert_not_called()

    async def test_pack_removal_stops_both_workers(self):
        self.service.pack.remove = Mock()
        self.service.worker.shutdown = Mock()
        self.service.speech_worker.shutdown = Mock()
        self.service.remove_pack()
        self.service.worker.shutdown.assert_called_once()
        self.service.speech_worker.shutdown.assert_called_once()
        self.service.pack.remove.assert_called_once()
