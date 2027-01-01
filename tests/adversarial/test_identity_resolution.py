import json
from memlite.models import RelationType


def test_state_identity_resolution_links_via_ref_without_source_id(make_mem):
    mem = make_mem(identity_keys=["ref", "record_id"])
    decision = mem.add(json.dumps({
        "ref": "DEC-001",
        "title": "Database migration policy",
        "body": "Always rehearse migrations before applying them.",
    }))
    approval = mem.add(json.dumps({
        "record_id": "approval-001",
        "approved": [{"ref": "DEC-001", "status": "approved"}],
    }))

    rels = mem.storage.get_relations(user_id="adv_user")
    assert any(
        r.relation_type == RelationType.CAUSAL
        and r.source_id == approval.id
        and r.target_id == decision.id
        and r.metadata.get("explicit_ref") == "DEC-001"
        for r in rels
    )


def test_state_same_ref_deduplicates_without_duplicate_active_entities(make_mem):
    mem = make_mem(identity_keys=["ref"])
    mem.add(
        json.dumps({"ref": "DEC-001", "body": "Initial migration policy."}),
        update_existing=True,
    )
    mem.add(
        json.dumps({"ref": "DEC-001", "body": "Initial migration policy."}),
        update_existing=True,
    )
    active = mem.get_all(include_archived=False)
    assert len(active) == 1
