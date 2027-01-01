import json


def test_state_historical_and_current_temporal_records_coexist(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    r1 = mem.add(
        json.dumps({
            "source_id": "ops/deploy/001",
            "valid_from": "2026-01-01",
            "valid_until": "2026-06-30",
            "body": "Production deployments happen at 10 AM.",
        }),
        update_existing=True,
    )
    r2 = mem.add(
        json.dumps({
            "source_id": "ops/deploy/002",
            "valid_from": "2026-07-01",
            "body": "Production deployments happen at 2 PM.",
        }),
        update_existing=True,
    )
    assert mem.storage.get_memory(r1.id).is_archived is False
    assert mem.storage.get_memory(r2.id).is_archived is False
    assert len(mem.get_all(include_archived=False)) == 2
