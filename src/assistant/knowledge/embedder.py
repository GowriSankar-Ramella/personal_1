"""Turning text into vectors ("embeddings") for meaning-based search, ON THIS MACHINE.

Two embedders:
  minilm  all-MiniLM-L6-v2, a small neural model run locally with onnxruntime
          (the one Chroma uses by default). Finds passages with the same MEANING
          in different words ("funding" ~ "grant"). Its files (~80 MB) are
          downloaded ONCE, only when the user runs `assistant knowledge setup-model`,
          into <data_dir>/knowledge/models. Never downloaded behind the user's back:
          the only traffic the app makes on its own is LLM calls.
  hash    a simple built-in one: hashed words, word pairs and letter triples.
          No download, instant, catches spelling variants and shared words, but
          not synonyms. Used when the model is not set up, and in tests.

knowledge_embedder = "auto" picks minilm if its files are there, else hash.
Vectors from different embedders are never mixed: each has its own Chroma
collection, and switching fills the new one from the stored passages.
"""
import hashlib
import math
import re
import threading
from functools import lru_cache
from pathlib import Path

DIMENSIONS_HASH = 512
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def model_dir(settings) -> Path:
    return settings.knowledge_dir / "models" / "all-MiniLM-L6-v2"


def model_ready(settings) -> bool:
    return (model_dir(settings) / "onnx" / "model.onnx").exists()


def setup_model(settings) -> Path:
    """Download the MiniLM files (the one deliberate non-LLM download; run by the user)."""
    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2
    ONNXMiniLM_L6_V2.DOWNLOAD_PATH = model_dir(settings)
    ONNXMiniLM_L6_V2()._download_model_if_not_exists()
    return model_dir(settings)


class HashEmbedder:
    name = "hash"
    # Shares no meaning, only surface features: a cosine of 0.35 is already a strong match.
    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    @staticmethod
    def _one(text: str) -> list[float]:
        vector = [0.0] * DIMENSIONS_HASH
        words = [w.lower() for w in _WORD.findall(text)]
        features = words + [f"{a} {b}" for a, b in zip(words, words[1:])]
        for word in words:
            padded = f"#{word}#"
            features += [padded[i:i + 3] for i in range(len(padded) - 2)]
        for feature in features:
            digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "little") % DIMENSIONS_HASH
            sign = 1.0 if digest[4] & 1 else -1.0
            weight = 1.0 if " " not in feature and len(feature) > 3 else 0.5
            vector[index] += sign * weight
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]


class MiniLMEmbedder:
    name = "minilm"
    _lock = threading.Lock()

    def __init__(self, folder: Path):
        from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2
        ONNXMiniLM_L6_V2.DOWNLOAD_PATH = folder        # already there: model_ready() was checked
        self._fn = ONNXMiniLM_L6_V2()

    def embed(self, texts: list[str]) -> list[list[float]]:
        with self._lock:                                 # onnxruntime session: one batch at a time
            return [list(map(float, v)) for v in self._fn(texts)]


@lru_cache(maxsize=4)
def _minilm(folder: str) -> MiniLMEmbedder:
    return MiniLMEmbedder(Path(folder))


def get_embedder(settings):
    choice = settings.knowledge_embedder
    if choice == "hash" or (choice == "auto" and not model_ready(settings)):
        return HashEmbedder()
    if not model_ready(settings):
        raise RuntimeError("knowledge_embedder is 'minilm' but the model is not set up: "
                           "run `assistant knowledge setup-model` (downloads ~80 MB once)")
    return _minilm(str(model_dir(settings)))
