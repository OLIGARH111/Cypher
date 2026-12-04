"""Acoustic phoneme keyword spotting: no speech transcription before wake detection."""
from pathlib import Path
import threading


class NeuralWake:
    def __init__(self):
        self._models = {}
        self._threshold = None
        self._lock = threading.Lock()

    def detect(self, samples, threshold=0.25, language=None):
        import numpy as np
        import sherpa_onnx
        import cypher_kws_models
        with self._lock:
            if threshold != self._threshold:
                self._models = {}
                self._threshold = threshold
            root = Path(cypher_kws_models.__file__).parent
            for lang in ([language] if language in ("en", "ru") else ["ru", "en"]):
                if lang not in self._models:
                    path = root / lang
                    self._models[lang] = sherpa_onnx.KeywordSpotter(
                        tokens=str(path/'tokens.txt'), encoder=str(path/'encoder.onnx'),
                        decoder=str(path/'decoder.onnx'), joiner=str(path/'joiner.onnx'),
                        keywords_file=str(path/'keywords.txt'), num_threads=2,
                        keywords_score=1.5, keywords_threshold=threshold, num_trailing_blanks=1)
                model = self._models[lang]
                stream = model.create_stream()
                # Prime the left context of VAD-trimmed desktop utterances.
                stream.accept_waveform(16000, np.zeros(9600, dtype=np.float32))
                stream.accept_waveform(16000, np.asarray(samples, dtype=np.float32))
                stream.accept_waveform(16000, np.zeros(16000, dtype=np.float32))
                stream.input_finished()
                while model.is_ready(stream):
                    model.decode_stream(stream)
                    if model.get_result(stream):
                        model.reset_stream(stream)
                        return True
            return False
