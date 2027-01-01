from memlite.config import MemLiteConfig
from memlite.memory import Memory
from memlite.models import MemorySearchResult


def _make_memory(tmp_path, abstention_enabled=True, **config_kwargs):
    cfg = MemLiteConfig(
        db_path=str(tmp_path / "test_abstention.db"),
        embedding_provider="openai",
        embedding_model="BAAI/bge-small-en-v1.5",
        openai_api_key="dummy-key-not-used",
        abstention_enabled=abstention_enabled,
        **config_kwargs,
    )
    mem = Memory(config=cfg, user_id="u1")
    return mem


def _stub_retrieve(mem, results):
    mem.retriever.retrieve = lambda **kwargs: results


def test_abstains_on_low_raw_similarity_and_low_keyword_coverage(tmp_path):
    mem = _make_memory(tmp_path)
    _stub_retrieve(
        mem,
        [
            MemorySearchResult(
                id="m1",
                content="Structured application logs emit JSON via structlog and scrub PII fields.",
                similarity=0.51,
                keyword_score=1.0,  # Inflated BM25 single-word match must NOT defeat abstention
                score=0.93,         # Inflated pool-relative score must NOT defeat abstention
            )
        ],
    )
    res = mem.search("What is the guest Wi-Fi password for the Austin office?", k=3)
    assert res["abstained"] is True
    assert res["abstain_reason"] == "low_relevance"
    assert res["memories"] == []
    assert res["details"] == []
    assert res["confidence"] == 0.0


def test_does_not_abstain_when_raw_similarity_meets_floor(tmp_path):
    mem = _make_memory(tmp_path)
    _stub_retrieve(
        mem,
        [
            MemorySearchResult(
                id="m1",
                content="Primary transactional database is PostgreSQL 16 on port 6432.",
                similarity=0.78,
                keyword_score=0.5,
                score=0.88,
            )
        ],
    )
    res = mem.search("Which primary database do we use?", k=3)
    assert res["abstained"] is False
    assert res["abstain_reason"] is None
    assert len(res["memories"]) == 1
    assert res["confidence"] == 0.88


def test_identifier_match_bypasses_raw_similarity_floor(tmp_path):
    mem = _make_memory(tmp_path)
    _stub_retrieve(
        mem,
        [
            MemorySearchResult(
                id="m1",
                content="Analytics reporting queries must target ANALYTICS_DB_URL replica.",
                similarity=0.45,
                keyword_score=0.2,
                score=0.60,
            )
        ],
    )
    res = mem.search("check ANALYTICS_DB_URL rotation policy", k=3)
    assert res["abstained"] is False
    assert len(res["memories"]) == 1


def test_short_keyword_lookup_bypasses_raw_similarity_floor(tmp_path):
    mem = _make_memory(tmp_path)
    _stub_retrieve(
        mem,
        [
            MemorySearchResult(
                id="m1",
                content="Safety gate approved decision 0019 for production rollouts.",
                similarity=0.50,
                keyword_score=1.0,
                score=0.75,
            )
        ],
    )
    res = mem.search("safety", k=3)
    assert res["abstained"] is False
    assert len(res["memories"]) == 1


def test_per_call_abstain_override_disables_gate(tmp_path):
    mem = _make_memory(tmp_path)
    _stub_retrieve(
        mem,
        [
            MemorySearchResult(
                id="m1",
                content="Unrelated memory content.",
                similarity=0.30,
                keyword_score=0.0,
                score=0.80,
            )
        ],
    )
    res = mem.search("completely unrelated query", k=3, abstain=False)
    assert res["abstained"] is False
    assert len(res["memories"]) == 1


def test_config_abstention_disabled_globally(tmp_path):
    mem = _make_memory(tmp_path, abstention_enabled=False)
    _stub_retrieve(
        mem,
        [
            MemorySearchResult(
                id="m1",
                content="Unrelated memory content.",
                similarity=0.25,
                keyword_score=0.0,
                score=0.70,
            )
        ],
    )
    res = mem.search("completely unrelated query", k=3)
    assert res["abstained"] is False
    assert len(res["memories"]) == 1


def test_model_aware_abstention_threshold_defaults():
    assert MemLiteConfig().abstention_enabled is False
    assert MemLiteConfig(embedding_model="BAAI/bge-small-en-v1.5").get_abstain_min_similarity() == 0.62
    assert MemLiteConfig(embedding_model="all-MiniLM-L6-v2").get_abstain_min_similarity() == 0.40
    assert MemLiteConfig(embedding_model="nomic-embed-text").get_abstain_min_similarity() == 0.50
    assert MemLiteConfig(embedding_model="unknown-model").get_abstain_min_similarity() == 0.0
    assert (
        MemLiteConfig(
            embedding_model="BAAI/bge-small-en-v1.5",
            abstain_min_similarity=0.75,
        ).get_abstain_min_similarity()
        == 0.75
    )
