import json
from memlite.models import RelationType


def test_state_exact_boundary_matching_for_project_1_10_100_1000(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    created = {}
    for pid in ("project/1", "project/10", "project/100", "project/1000"):
        created[pid] = mem.add(json.dumps({
            "source_id": pid,
            "status": "approved",
            "body": f"Approved policy for {pid}.",
        }))

    app10 = mem.add(json.dumps({
        "source_id": "approval/10",
        "approved": "project/10",
        "body": "Approval for project/10 only.",
    }))
    rep100 = mem.add(json.dumps({
        "source_id": "decision/100-new",
        "status": "approved",
        "supersedes": [{"source_id": "project/100"}],
        "body": "Replaces project/100 only.",
    }))

    rels = mem.storage.get_relations(user_id="adv_user")
    app10_targets = {r.target_id for r in rels if r.source_id == app10.id and r.metadata.get("explicit_ref")}
    assert app10_targets == {created["project/10"].id}

    sup_targets = {r.target_id for r in rels if r.source_id == rep100.id and r.relation_type == RelationType.SUPERSEDES}
    assert sup_targets == {created["project/100"].id}
    assert created["project/1"].id not in sup_targets
    assert created["project/10"].id not in sup_targets
    assert created["project/1000"].id not in sup_targets
