import json
from memlite.models import RelationType


def test_state_and_retrieval_multihop_atlas_chain(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    mem.add(json.dumps({"source_id": "project/001", "body": "Project: Atlas."}))
    mem.add(json.dumps({"source_id": "architecture/001", "body": "Project Atlas uses PostgreSQL."}))
    d1 = mem.add(json.dumps({
        "source_id": "decision/001",
        "status": "approved",
        "body": "All Atlas database migrations require dry-run.",
    }), status="approved")
    app = mem.add(json.dumps({
        "source_id": "approval/001",
        "status": "approved",
        "approved": "decision/001",
        "body": "Decision decision/001 was approved by the engineering lead.",
    }), status="approved")
    mem.add(json.dumps({"source_id": "deployment/001", "body": "Atlas deploys every Friday."}))

    rels = mem.storage.get_relations(user_id="adv_user")
    assert any(
        r.relation_type == RelationType.CAUSAL
        and r.source_id == app.id
        and r.target_id == d1.id
        for r in rels
    )

    res = mem.search("Which approved decision governs Atlas database migrations?", k=2)
    ids = [json.loads(m)["source_id"] for m in res["memories"]]
    assert "decision/001" in ids and "approval/001" in ids
