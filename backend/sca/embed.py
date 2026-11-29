import hashlib
import math
import re
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from .config import settings

DIM = 384
_word = re.compile(r"[a-z0-9]+")


def _hash_embed(text: str) -> list[float]:
    v = [0.0] * DIM
    for w in _word.findall(text.lower()):
        h = int.from_bytes(hashlib.blake2b(w.encode(), digest_size=8).digest(), "big")
        v[h % DIM] += 1.0 if (h >> 32) & 1 else -1.0
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


@lru_cache(maxsize=1)
def _model() -> Any:
    from fastembed import TextEmbedding

    return TextEmbedding("BAAI/bge-small-en-v1.5")


def embed(texts: Sequence[str]) -> list[list[float]]:
    if settings.embedder == "hash":
        return [_hash_embed(t) for t in texts]
    return [[float(x) for x in v] for v in _model().embed(list(texts))]


def vec(v: Sequence[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
