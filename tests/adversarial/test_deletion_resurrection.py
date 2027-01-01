def test_state_deleted_memory_never_reappears_in_active_search_or_sqlite(make_mem):
    mem = make_mem()
    secret_phrase = "Always use Python for backend projects xyzzy_sentinel_8841."
    item = mem.add(secret_phrase, metadata={"source_id": "user/preference/001"})

    mem.delete(item.id)
    assert mem.storage.get_memory(item.id) is None
    assert mem.get_all(include_archived=True) == []

    res = mem.search("Which backend language does the user prefer?", k=5)
    assert not any("xyzzy_sentinel_8841" in m for m in res["memories"])

    # Verify raw SQLite bytes do not retain the deleted phrase
    with open(mem.config.db_path, "rb") as fh:
        raw = fh.read()
    assert b"xyzzy_sentinel_8841" not in raw
