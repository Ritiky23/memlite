import json


def test_state_unapproved_conflicting_notes_both_survive(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    a = mem.add(
        json.dumps({
            "source_id": "team/note/001",
            "author": "employee-a",
            "body": "The API uses PostgreSQL.",
        }),
        update_existing=True,
    )
    b = mem.add(
        json.dumps({
            "source_id": "team/note/002",
            "author": "employee-b",
            "body": "The API uses MongoDB.",
        }),
        update_existing=True,
    )
    assert mem.storage.get_memory(a.id).is_archived is False
    assert mem.storage.get_memory(b.id).is_archived is False


def test_retrieval_exposes_both_conflicting_records(make_mem):
    mem = make_mem()
    mem.add("The API uses PostgreSQL. (employee-a)")
    mem.add("The API uses MongoDB. (employee-b)")

    res = mem.search("Which database does the API use?", k=2)
    joined = " ".join(res["memories"])
    assert "PostgreSQL" in joined and "MongoDB" in joined
