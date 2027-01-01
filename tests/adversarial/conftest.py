import hashlib
import math
import re
from typing import List

import pytest

from memlite.config import MemLiteConfig
from memlite.memory import Memory


def _hash_embed(text: str, dim: int = 64) -> List[float]:
    """Deterministic, zero-network lexical hashed embedding for fast CI tests."""
    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9_./:-]+", (text or "").lower())
    for tok in tokens:
        h = int(hashlib.sha256(tok.encode("utf-8")).hexdigest()[:8], 16)
        vec[h % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


@pytest.fixture
def make_mem(tmp_path):
    """Factory creating an isolated SQLite-backed Memory with deterministic embeddings."""
    counter = {"n": 0}

    def _factory(**cfg_kwargs) -> Memory:
        counter["n"] += 1
        cfg = MemLiteConfig(
            db_path=str(tmp_path / f"adv_{counter['n']}.db"),
            embedding_provider="openai",
            embedding_model="BAAI/bge-small-en-v1.5",
            openai_api_key="dummy-not-used",
            **cfg_kwargs,
        )
        mem = Memory(config=cfg, user_id=cfg_kwargs.pop("user_id", "adv_user") if "user_id" in cfg_kwargs else "adv_user")
        mem.embedder.embed_text = _hash_embed
        mem.embedder.embed_batch = lambda texts: [_hash_embed(t) for t in texts]
        mem._evaluate_memory_with_llm = mem._heuristic_evaluate
        return mem

    return _factory
