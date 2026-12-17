"""Text embedders for the vector half of hybrid search.

The default needs no model and no network: character n-grams and words hashed into a fixed number of
dimensions. It ranks spelling variants, abbreviations and shared vocabulary close together, which is what
entity lookup needs, but it does not know that "cancel" and "terminate" mean the same. For that, install
sentence-transformers and set ONTOSVC_EMBEDDER=st:<model name>; the index is rebuilt with `ontosvc search reindex`.
"""
from __future__ import annotations

import os
import re
import zlib
from typing import Protocol

import numpy as np

_WORD = re.compile(r"[a-z0-9]+")


class Embedder(Protocol):
    name: str
    dims: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    def __init__(self, dims: int = 256):
        self.dims, self.name = dims, f"hash-{dims}"

    def _one(self, text: str) -> list[float]:
        v = np.zeros(self.dims, dtype=np.float32)
        words = _WORD.findall(re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "").lower())[:400]
        feats: list[tuple[str, float]] = [(f"w:{w}", 1.0) for w in words]
        for w in words:
            p = f"^{w}$"
            feats += [(f"g:{p[i:i + n]}", 0.5) for n in (3, 4) for i in range(len(p) - n + 1)]
        feats += [(f"b:{a} {b}", 0.7) for a, b in zip(words, words[1:])]
        for f, wt in feats:
            h = zlib.crc32(f.encode())
            v[h % self.dims] += wt if (h >> 16) & 1 else -wt
        n = float(np.linalg.norm(v))
        if n == 0:
            v[0] = 1.0  # cosine similarity is undefined for a zero vector and Elasticsearch rejects it
            return v.tolist()
        return (v / n).round(5).tolist()

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]


class SentenceTransformerEmbedder:
    def __init__(self, model: str):
        from sentence_transformers import SentenceTransformer  # optional dependency

        self.model = SentenceTransformer(model)
        self.dims = int(self.model.get_sentence_embedding_dimension())
        self.name = f"st:{model}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self.model.encode(texts, normalize_embeddings=True, show_progress_bar=False).tolist() if texts else []


def make_embedder(spec: str | None = None) -> Embedder:
    spec = spec or os.environ.get("ONTOSVC_EMBEDDER", "hash")
    if spec.startswith("st:"):
        return SentenceTransformerEmbedder(spec[3:])
    if spec.startswith("hash"):
        return HashEmbedder(int(spec.split("-")[1]) if "-" in spec else 256)
    raise ValueError(f"unknown embedder {spec!r} (hash, hash-<dims>, st:<model>)")
