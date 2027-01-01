import json


def test_state_all_three_scopes_remain_active(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    mem.add("Redis TTL is 3600 seconds.", scope="production", metadata={"source_id": "config/001"}, update_existing=True)
    mem.add("Redis TTL is 300 seconds.", scope="staging", metadata={"source_id": "config/002"}, update_existing=True)
    mem.add("Redis TTL is 60 seconds.", scope="development", metadata={"source_id": "config/003"}, update_existing=True)

    active = mem.get_all(include_archived=False)
    assert len(active) == 3
    scopes = {m.metadata.get("scope") for m in active}
    assert scopes == {"production", "staging", "development"}


def test_retrieval_environment_specific_queries_return_correct_scope(make_mem):
    mem = make_mem()
    mem.add("Production Redis TTL is 3600 seconds.", scope="production")
    mem.add("Staging Redis TTL is 300 seconds.", scope="staging")
    mem.add("Development Redis TTL is 60 seconds.", scope="development")

    prod_res = mem.search("What is the Redis TTL in production?", k=1)
    assert "3600" in prod_res["memories"][0]

    stg_res = mem.search("What is the Redis TTL in staging?", k=1)
    assert "300" in stg_res["memories"][0]

    all_res = mem.search("What is the Redis TTL across all environments?", k=3)
    joined = " ".join(all_res["memories"])
    assert "3600" in joined and "300" in joined and "60" in joined
