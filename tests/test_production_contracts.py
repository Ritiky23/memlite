import hashlib
import math
import re

from memlite.config import MemLiteConfig
from memlite.memory import Memory


def _hash_embed(text: str, dim: int = 32):
    vec = [0.0] * dim
    for tok in re.findall(r"[a-z0-9_./:-]+", (text or "").lower()):
        h = int(hashlib.sha256(tok.encode("utf-8")).hexdigest()[:8], 16)
        vec[h % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _make_mem(db_path: str, user_id: str = "org_u1") -> Memory:
    cfg = MemLiteConfig(
        db_path=db_path,
        embedding_provider="openai",
        embedding_model="BAAI/bge-small-en-v1.5",
        openai_api_key="dummy-not-used",
    )
    mem = Memory(config=cfg, user_id=user_id)
    mem.embedder.embed_text = _hash_embed
    mem.embedder.embed_batch = lambda texts: [_hash_embed(t) for t in texts]
    mem._evaluate_memory_with_llm = mem._heuristic_evaluate
    return mem


def test_search_response_schema_version_and_typed_provenance(tmp_path):
    mem = _make_mem(str(tmp_path / "prov.db"))
    item = mem.add(
        "Use mTLS for all internal payment RPCs.",
        status="approved",
        scope="production",
        approved_by="sec-lead",
        metadata={"revision": "r2", "content_sha256": "deadbeef1234"},
    )
    res = mem.search("mTLS internal payment RPCs", k=2)
    assert res["schema_version"] == "1.0"
    assert len(res["details"]) == 1
    d = res["details"][0]
    assert d["id"] == item.id
    assert d["status"] == "approved"
    assert d["approved_by"] == "sec-lead"
    assert d["scope"] == "production"
    assert d["revision"] == "r2"
    assert d["content_sha256"] == "deadbeef1234"
    assert d["superseded_by"] is None


def test_approve_lifecycle_method_promotes_proposal(tmp_path):
    mem = _make_mem(str(tmp_path / "approve.db"))
    draft = mem.add("Cache catalog responses for 300 seconds.", status="proposed", scope="production")
    assert draft.metadata["status"] == "proposed"

    updated = mem.approve(draft.id, approved_by="platform-lead", revision="r1", content_sha256="AABBCC")
    assert updated is not None
    assert updated.metadata["status"] == "approved"
    assert updated.metadata["approved_by"] == "platform-lead"
    assert updated.metadata["revision"] == "r1"
    assert updated.metadata["content_sha256"] == "aabbcc"
    assert "approved_at" in updated.metadata

    res = mem.search("catalog responses 300 seconds", k=1)
    assert res["details"][0]["status"] == "approved"
    assert res["details"][0]["approved_by"] == "platform-lead"


def test_revoke_lifecycle_method_archives_and_hides_from_search(tmp_path):
    mem = _make_mem(str(tmp_path / "revoke.db"))
    item = mem.add("Temporary exception allowing HTTP on staging gateway.", status="approved")

    revoked = mem.revoke(item.id, reason="TLS cert installed")
    assert revoked is not None
    assert revoked.is_archived is True
    assert revoked.metadata["status"] == "revoked"
    assert revoked.metadata["revoked_reason"] == "TLS cert installed"
    assert "revoked_at" in revoked.metadata

    res = mem.search("Temporary exception HTTP staging gateway", k=3)
    assert all(d["id"] != item.id for d in res["details"])


def test_supersede_lifecycle_method_enforces_allowlist(tmp_path):
    mem = _make_mem(str(tmp_path / "sup.db"))
    v1 = mem.add("Retry payment requests 3 times.", status="approved", scope="production")

    # Unapproved supersede attempt must NOT archive approved v1
    mem.supersede(v1.id, "Retry payment requests 10 times.", status="proposed")
    assert mem.storage.get_memory(v1.id).is_archived is False

    # Approved supersede cleanly archives v1 and links v2
    v2 = mem.supersede(
        v1.id,
        "Retry payment requests 4 times with jitter.",
        status="approved",
        approved_by="payments-lead",
        scope="production",
    )
    reloaded_v1 = mem.storage.get_memory(v1.id)
    assert reloaded_v1.is_archived is True
    assert reloaded_v1.superseded_by == v2.id


def test_cross_process_cache_invalidation_via_data_version(tmp_path):
    db_path = str(tmp_path / "shared.db")
    reader = _make_mem(db_path, user_id="shared_user")
    writer = _make_mem(db_path, user_id="shared_user")

    reader.add("Initial architecture uses PostgreSQL 16.", status="approved")
    first = reader.search("PostgreSQL", k=5)
    assert len(first["details"]) == 1

    # Simulate a second worker process committing directly to the shared SQLite file
    external = writer.add("New service uses Redis Streams for job fanout.", status="approved")
    assert external.id != first["details"][0]["id"]

    # Reader's next search must detect the change and return the new record
    second = reader.search("Redis Streams job fanout", k=5)
    assert any(d["id"] == external.id for d in second["details"])


def test_deferred_approval_completes_supersession_and_retires_old(tmp_path):
    """Jonah's exact case 1: propose replacement first, approve later -> old must retire."""
    mem = _make_mem(str(tmp_path / "deferred.db"))
    a = mem.add("Refunds over 100 euros need a second person.", status="approved")
    b = mem.supersede(a.id, "Refunds over 100 euros go out at once.", status="proposed")

    # While b is still proposed, a stays active and approved
    assert mem.storage.get_memory(a.id).is_archived is False
    assert mem.storage.get_memory(a.id).superseded_by is None

    # Now approve b -> a must be archived and superseded_by=b.id
    mem.approve(b.id, approved_by="finance-lead")
    reloaded_a = mem.storage.get_memory(a.id)
    reloaded_b = mem.storage.get_memory(b.id)
    assert reloaded_a.is_archived is True
    assert reloaded_a.superseded_by == b.id
    assert reloaded_b.is_archived is False
    assert reloaded_b.metadata["status"] == "approved"

    res = mem.search("Refunds over 100 euros", k=5)
    ids = [d["id"] for d in res["details"]]
    assert b.id in ids
    assert a.id not in ids


def test_approve_already_superseded_memory_raises_and_does_not_resurrect(tmp_path):
    """Jonah's exact case 2: approving an already-replaced memory must refuse to resurrect it."""
    import pytest

    mem = _make_mem(str(tmp_path / "no_resurrect.db"))
    a = mem.add("Refunds over 100 euros need a second person.", status="approved")
    b = mem.supersede(a.id, "Refunds over 100 euros go out at once.", status="approved")

    with pytest.raises(ValueError, match="already superseded"):
        mem.approve(a.id, approved_by="stale-approver")

    reloaded_a = mem.storage.get_memory(a.id)
    assert reloaded_a.is_archived is True
    assert reloaded_a.superseded_by == b.id
    res = mem.search("Refunds over 100 euros", k=5)
    ids = [d["id"] for d in res["details"]]
    assert b.id in ids
    assert a.id not in ids


def test_deferred_approval_completes_json_proposed_supersedes_edge(tmp_path):
    """When a JSON proposal references an approved record via `supersedes`,
    approving the proposal later should retire the original."""
    import json

    mem = _make_mem(str(tmp_path / "deferred_json.db"))
    a = mem.add(json.dumps({
        "source_id": "fin/pol/01",
        "status": "approved",
        "body": "Refunds over 100 euros need a second person.",
    }))
    b = mem.add(json.dumps({
        "source_id": "fin/pol/02",
        "status": "proposed",
        "supersedes": [{"source_id": "fin/pol/01"}],
        "body": "Refunds over 100 euros go out at once.",
    }))
    assert mem.storage.get_memory(a.id).is_archived is False

    mem.approve(b.id, approved_by="cfo")
    reloaded_a = mem.storage.get_memory(a.id)
    assert reloaded_a.is_archived is True
    assert reloaded_a.superseded_by == b.id
