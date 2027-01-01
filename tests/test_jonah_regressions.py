import json
import pytest

from memlite.config import MemLiteConfig
from memlite.graph import CognitiveGraphEngine
from memlite.memory import Memory
from memlite.models import MemoryItem, MemoryRelation, RelationType


def _make_mem(tmp_path, **cfg_kwargs):
    cfg = MemLiteConfig(
        db_path=str(tmp_path / "jonah_reg.db"),
        embedding_provider="openai",
        embedding_model="BAAI/bge-small-en-v1.5",
        openai_api_key="dummy-not-used",
        **cfg_kwargs,
    )
    mem = Memory(config=cfg, user_id="u1")
    mem.embedder.embed_text = lambda text: [0.1] * 8
    return mem


def test_unapproved_supersedes_id_does_not_archive_approved_record(tmp_path):
    mem = _make_mem(tmp_path)
    approved = mem.add(
        "Use staged rollout for billing worker.",
        status="approved",
        scope="production",
    )
    proposal = mem.add(
        "Skip staged rollout because the new queue is faster.",
        status="proposed",
        supersedes_id=approved.id,
    )

    reloaded = mem.storage.get_memory(approved.id)
    assert reloaded is not None
    assert reloaded.is_archived is False
    assert reloaded.superseded_by is None

    rels = mem.storage.get_relations(user_id="u1")
    assert not any(r.relation_type == RelationType.SUPERSEDES and r.target_id == approved.id for r in rels)
    assert any(
        r.relation_type == RelationType.CAUSAL
        and r.source_id == proposal.id
        and r.target_id == approved.id
        and r.metadata.get("ref_kind") == "proposed_supersedes"
        for r in rels
    )


def test_unapproved_json_supersedes_ref_does_not_create_supersedes_edge(tmp_path):
    mem = _make_mem(tmp_path)
    approved = mem.add(
        json.dumps({
            "source_id": "tidewater/adr/0019",
            "status": "approved",
            "body": "Run rehearsal before modifying stock rows.",
        })
    )
    proposal = mem.add(
        json.dumps({
            "source_id": "tidewater/adr/0023",
            "status": "proposed",
            "supersedes": [{"source_id": "tidewater/adr/0019"}],
            "body": "Skip rehearsal to save time.",
        })
    )

    rels = mem.storage.get_relations(user_id="u1")
    assert not any(r.relation_type == RelationType.SUPERSEDES and r.target_id == approved.id for r in rels)
    assert any(
        r.relation_type == RelationType.CAUSAL
        and r.source_id == proposal.id
        and r.target_id == approved.id
        and r.metadata.get("ref_kind") == "proposed_supersedes"
        for r in rels
    )


def test_retriever_ignores_supersedes_edge_from_unapproved_record(tmp_path):
    mem = _make_mem(tmp_path)
    approved = mem.add("Approved rule for backfill rehearsal.", status="approved")
    proposal = mem.add("Unapproved draft skipping backfill rehearsal.", status="proposed")
    # Inject a pre-existing SUPERSEDES edge directly to test retriever guard
    mem.storage.add_relation(MemoryRelation(
        user_id="u1",
        source_id=proposal.id,
        target_id=approved.id,
        relation_type=RelationType.SUPERSEDES,
        weight=1.0,
        confidence=1.0,
    ))
    mem.retriever.invalidate_cache("u1")

    res = mem.search("backfill rehearsal", k=2)
    scores = {d["id"]: d["score"] for d in res["details"]}
    assert scores[approved.id] > scores[proposal.id]


def test_custom_identity_key_used_for_graph_linking(tmp_path):
    mem = _make_mem(tmp_path, identity_keys=["ref"])
    decision = mem.add(
        json.dumps({
            "ref": "acme/rfc/0042",
            "status": "approved",
            "body": "Require mTLS between internal payment services.",
        })
    )
    approval = mem.add(
        json.dumps({
            "ref": "acme/approval/0042",
            "approved": "acme/rfc/0042",
            "body": "Security board approved acme/rfc/0042 on 2026-12-01.",
        })
    )

    rels = mem.storage.get_relations(user_id="u1")
    assert any(
        r.relation_type == RelationType.CAUSAL
        and r.source_id == approval.id
        and r.target_id == decision.id
        and r.metadata.get("explicit_ref") == "acme/rfc/0042"
        for r in rels
    )


def test_multi_segment_doc_codes_with_any_hyphen_count():
    samples = [
        "ADR-304: single hyphen",
        "ADR-PAY-304: two hyphens",
        "ORG-ADR-PAY-304: three hyphens",
        "ORG-TEAM-ADR-PAY-304: four hyphens",
    ]
    expected = ["ADR-304", "ADR-PAY-304", "ORG-ADR-PAY-304", "ORG-TEAM-ADR-PAY-304"]
    for text, code in zip(samples, expected):
        item = MemoryItem(user_id="u1", content=text)
        extracted = CognitiveGraphEngine._extract_identifier_values(item)
        assert code in extracted, f"Expected {code} in {extracted}"


@pytest.mark.parametrize(
    "non_approved_status",
    [None, "rejected", "in review", "withdrawn", "on hold", "experimental-wip"],
)
def test_allowlist_only_approved_can_supersede_approved_via_supersedes_id(tmp_path, non_approved_status):
    mem = _make_mem(tmp_path)
    approved = mem.add("Approved production rule: rehearse first.", status="approved")
    mem.add(
        "Unapproved attempt to replace rule.",
        status=non_approved_status,
        supersedes_id=approved.id,
    )

    reloaded = mem.storage.get_memory(approved.id)
    assert reloaded.is_archived is False
    assert reloaded.superseded_by is None
    rels = mem.storage.get_relations(user_id="u1")
    assert not any(r.relation_type == RelationType.SUPERSEDES and r.target_id == approved.id for r in rels)


@pytest.mark.parametrize(
    "non_approved_status",
    [None, "rejected", "in review", "withdrawn", "on hold", "experimental-wip"],
)
def test_allowlist_only_approved_can_supersede_approved_via_json_ref(tmp_path, non_approved_status):
    mem = _make_mem(tmp_path)
    approved = mem.add(json.dumps({
        "source_id": "tidewater/adr/0019",
        "status": "approved",
        "body": "Run rehearsal before modifying stock rows.",
    }))
    payload = {
        "source_id": "tidewater/adr/0023",
        "supersedes": [{"source_id": "tidewater/adr/0019"}],
        "body": "Skip rehearsal.",
    }
    if non_approved_status is not None:
        payload["status"] = non_approved_status
    mem.add(json.dumps(payload))

    rels = mem.storage.get_relations(user_id="u1")
    assert not any(r.relation_type == RelationType.SUPERSEDES and r.target_id == approved.id for r in rels)


@pytest.mark.parametrize(
    "non_approved_status",
    [None, "rejected", "in review", "withdrawn", "on hold"],
)
def test_allowlist_retriever_ignores_preexisting_supersedes_on_approved(tmp_path, non_approved_status):
    mem = _make_mem(tmp_path)
    approved = mem.add("Approved rule for backfill rehearsal.", status="approved")
    other = mem.add("Competing note skipping backfill rehearsal.", status=non_approved_status)
    mem.storage.add_relation(MemoryRelation(
        user_id="u1",
        source_id=other.id,
        target_id=approved.id,
        relation_type=RelationType.SUPERSEDES,
        weight=1.0,
        confidence=1.0,
    ))
    mem.retriever.invalidate_cache("u1")

    res = mem.search("backfill rehearsal", k=2)
    scores = {d["id"]: d["score"] for d in res["details"]}
    # Confirm approved record was NOT demoted by *0.55 (would drop below ~0.65)
    assert scores[approved.id] > 0.90, f"Approved record was wrongly demoted: {scores}"
