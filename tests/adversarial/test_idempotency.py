import json


def test_state_repeated_ingestion_same_id_same_content_is_idempotent(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    payload = json.dumps({"source_id": "idem/001", "body": "Idempotent record payload."})

    for _ in range(10):
        mem.add(payload, update_existing=True)

    active = mem.get_all(include_archived=False)
    assert len(active) == 1


def test_state_same_id_whitespace_variant_remains_single_active(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    mem.add(json.dumps({"source_id": "idem/002", "body": "Retry max 3 times."}), update_existing=True)
    mem.add(json.dumps({"source_id": "idem/002", "body": "Retry max 3 times."}) + "   \n", update_existing=True)

    active = mem.get_all(include_archived=False)
    assert len(active) == 1


def test_state_distinct_ids_same_content_follow_identity_rules(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    mem.add(json.dumps({"source_id": "idem/a", "body": "Shared policy text."}), update_existing=True)
    mem.add(json.dumps({"source_id": "idem/b", "body": "Shared policy text."}), update_existing=True)

    active = mem.get_all(include_archived=False)
    assert len(active) == 2
