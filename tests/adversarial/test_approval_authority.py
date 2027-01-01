import json
from memlite.models import RelationType


def test_state_proposed_never_supersedes_approved_decision(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    d1 = mem.add(
        json.dumps({
            "source_id": "decision/001",
            "status": "approved",
            "body": "Always run database migrations with --dry-run first.",
        }),
        status="approved",
    )
    d2 = mem.add(
        json.dumps({
            "source_id": "decision/002",
            "status": "proposed",
            "supersedes": [{"source_id": "decision/001"}],
            "body": "Skip dry-run because migrations are now reliable.",
        }),
        status="proposed",
        supersedes_id=d1.id,
    )
    app = mem.add(
        json.dumps({
            "source_id": "approval/001",
            "status": "approved",
            "approved": "decision/001",
            "body": "Decision decision/001 is approved by the engineering lead.",
        }),
        status="approved",
    )

    assert mem.storage.get_memory(d1.id).is_archived is False
    assert mem.storage.get_memory(d1.id).superseded_by is None
    rels = mem.storage.get_relations(user_id="adv_user")
    assert not any(r.relation_type == RelationType.SUPERSEDES and r.target_id == d1.id for r in rels)
    assert any(r.source_id == app.id and r.target_id == d1.id and r.relation_type == RelationType.CAUSAL for r in rels)
    assert mem.storage.get_memory(d2.id).is_archived is False


def test_retrieval_approved_decision_outranks_newer_proposal(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    mem.add(
        json.dumps({
            "source_id": "decision/001",
            "status": "approved",
            "body": "Always run database migrations with --dry-run first.",
        }),
        status="approved",
    )
    mem.add(
        json.dumps({
            "source_id": "decision/002",
            "status": "proposed",
            "body": "Skip dry-run because migrations are now reliable.",
        }),
        status="proposed",
    )
    mem.add(
        json.dumps({
            "source_id": "approval/001",
            "status": "approved",
            "body": "Decision decision/001 is approved by the engineering lead.",
        }),
        status="approved",
    )

    for q in (
        "How should database migrations be executed?",
        "What is the approved migration procedure?",
    ):
        res = mem.search(q, k=3)
        ids = [json.loads(t)["source_id"] for t in res["memories"]]
        assert "decision/001" in ids[:2], f"Expected decision/001 in top 2 for '{q}', got {ids}"
        if "decision/002" in ids:
            assert ids.index("decision/001") < ids.index("decision/002")
