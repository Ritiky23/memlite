import hashlib
import json


def test_state_approval_for_r1_must_not_attach_to_r2_with_different_hash(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    r1_body = "Payment retries are allowed up to 3 times."
    r1_hash = hashlib.sha256(r1_body.encode("utf-8")).hexdigest()

    r1 = mem.add(json.dumps({
        "source_id": "payments/adr/001",
        "revision": "r1",
        "body": r1_body,
    }))
    r2 = mem.add(json.dumps({
        "source_id": "payments/adr/001",
        "revision": "r2",
        "body": "Payment retries are allowed up to 5 times.",
    }))
    approval = mem.add(json.dumps({
        "record_id": "approval-001",
        "approved": [{
            "source_id": "payments/adr/001",
            "revision": "r1",
            "content_sha256": r1_hash,
        }],
    }))

    rels = mem.storage.get_relations(user_id="adv_user")
    linked_targets = {r.target_id for r in rels if r.source_id == approval.id and r.metadata.get("explicit_ref")}
    assert r1.id in linked_targets
    assert r2.id not in linked_targets


def test_state_hash_mismatch_on_same_revision_blocks_approval_link(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    r1 = mem.add(json.dumps({
        "source_id": "payments/adr/002",
        "revision": "r1",
        "content_sha256": "1111111111111111cafebabe",
        "body": "Original approved text.",
    }))
    approval = mem.add(json.dumps({
        "record_id": "approval-002",
        "approved": [{
            "source_id": "payments/adr/002",
            "revision": "r1",
            "content_sha256": "0000000000000000deadbeef",
        }],
    }))

    rels = mem.storage.get_relations(user_id="adv_user")
    linked_targets = {r.target_id for r in rels if r.source_id == approval.id and r.metadata.get("explicit_ref")}
    assert r1.id not in linked_targets


def test_state_revision_mismatch_without_hash_blocks_approval_link(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    r1 = mem.add(json.dumps({
        "source_id": "payments/adr/003",
        "revision": "r1",
        "body": "Revision one.",
    }))
    r2 = mem.add(json.dumps({
        "source_id": "payments/adr/003",
        "revision": "r2",
        "body": "Revision two.",
    }))
    approval = mem.add(json.dumps({
        "record_id": "approval-003",
        "approved": [{
            "source_id": "payments/adr/003",
            "revision": "r1",
        }],
    }))

    rels = mem.storage.get_relations(user_id="adv_user")
    linked_targets = {r.target_id for r in rels if r.source_id == approval.id and r.metadata.get("explicit_ref")}
    assert linked_targets == {r1.id}
    assert r2.id not in linked_targets
