"""Text normalisation and the pinned embedder used by canonicalisation and evaluation."""
from __future__ import annotations

import re
import uuid
import zlib
from functools import lru_cache
from typing import Protocol

import numpy as np

_WORD = re.compile(r"[a-z0-9]+")
_IRREGULAR = {"people": "person", "children": "child", "men": "man", "women": "woman",
              "data": "data", "status": "status", "series": "series", "analysis": "analysis",
              "sms": "sms", "sla": "sla", "has": "has", "is": "is", "was": "was", "its": "its",
              "this": "this", "does": "does", "uses": "use", "use": "use"}


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def singular(w: str) -> str:
    if w in _IRREGULAR:
        return _IRREGULAR[w]
    if len(w) <= 3:
        return w
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("sses", "shes", "ches", "xes", "zes")):
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def tokens(s: str) -> list[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)  # split CamelCase
    return _WORD.findall(s.lower().replace("_", " "))


def norm_label(s: str) -> str:
    """Strict-regime normalisation: lowercase, split camel case, singularise each token."""
    return " ".join(singular(t) for t in tokens(s))


def norm_name(s: str) -> str:
    """Entity name normalisation: case and punctuation only, no singularisation."""
    return " ".join(tokens(s))


def norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s.lower())).strip()


def token_f1(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    common = sum(min(ta.count(t), tb.count(t)) for t in set(ta))
    if not common:
        return 0.0
    p, r = common / len(ta), common / len(tb)
    return 2 * p * r / (p + r)


class Embedder(Protocol):
    version: str

    def embed(self, text: str) -> np.ndarray: ...


class HashEmbedder:
    """Deterministic character n-gram plus token hashing embedder.

    It needs no model download, so scores are reproducible anywhere. It captures
    lexical similarity only ("customer account" vs "account"), not synonymy
    ("client" vs "customer"); the extensional term of the similarity covers those.
    Swap in SentenceTransformerEmbedder for a semantic embedder.
    """

    def __init__(self, dim: int = 1024):
        self.dim = dim
        self.version = f"hash-ngram-v1-{dim}"
        self._cache: dict[str, np.ndarray] = {}

    def embed(self, text: str) -> np.ndarray:
        key = norm_label(text)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        v = np.zeros(self.dim, dtype=np.float32)
        toks = key.split()
        feats: list[tuple[str, float]] = [("w:" + t, 2.0) for t in toks]
        joined = " " + " ".join(toks) + " "
        for n in (3, 4):
            feats += [(f"c{n}:" + joined[i:i + n], 1.0) for i in range(max(0, len(joined) - n + 1))]
        for f, w in feats:
            h = zlib.crc32(f.encode())
            v[h % self.dim] += w if (h >> 16) & 1 else -w
        n = float(np.linalg.norm(v))
        if n:
            v /= n
        self._cache[key] = v
        return v


class SentenceTransformerEmbedder:  # pragma: no cover - optional dependency
    def __init__(self, model: str = "sentence-transformers/all-MiniLM-L6-v2"):
        from sentence_transformers import SentenceTransformer

        self._m = SentenceTransformer(model)
        self.version = f"st:{model}"

    @lru_cache(maxsize=50_000)
    def embed(self, text: str) -> np.ndarray:
        return self._m.encode(text, normalize_embeddings=True)


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.clip(np.dot(a, b), -1.0, 1.0))


def jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 0.0
    return len(a & b) / len(a | b)
