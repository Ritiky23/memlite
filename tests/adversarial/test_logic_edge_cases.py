import json
from memlite.models import RelationType


def test_logic_mixed_metadata_and_json_revision_binding(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    r1 = mem.add(
        json.dumps({"source_id": "svc/adr/10", "body": "Policy v1"}),
        metadata={"source_id": "svc/adr/10", "revision": "r1"},
    )
    r2 = mem.add(
        json.dumps({"source_id": "svc/adr/10", "body": "Policy v2"}),
        metadata={"source_id": "svc/adr/10", "revision": "r2"},
    )
    app = mem.add(json.dumps({
        "record_id": "app/10",
        "approved": [{"source_id": "svc/adr/10", "revision": "r1"}],
    }))
    rels = mem.storage.get_relations(user_id="adv_user")
    targets = {r.target_id for r in rels if r.source_id == app.id and r.metadata.get("explicit_ref")}
    assert targets == {r1.id}
    assert r2.id not in targets


def test_logic_target_missing_revision_does_not_match_revisioned_approval(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    unversioned = mem.add(json.dumps({
        "source_id": "svc/adr/20",
        "body": "Unversioned policy text.",
    }))
    app = mem.add(json.dumps({
        "record_id": "app/20",
        "approved": [{"source_id": "svc/adr/20", "revision": "r1"}],
    }))
    rels = mem.storage.get_relations(user_id="adv_user")
    targets = {r.target_id for r in rels if r.source_id == app.id and r.metadata.get("explicit_ref")}
    assert unversioned.id not in targets


def test_logic_case_insensitive_explicit_sha256_match(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    doc = mem.add(json.dumps({
        "source_id": "svc/adr/30",
        "revision": "r1",
        "content_sha256": "ABCDEF0123456789",
        "body": "Uppercase hash doc.",
    }))
    app = mem.add(json.dumps({
        "record_id": "app/30",
        "approved": [{
            "source_id": "svc/adr/30",
            "revision": "r1",
            "content_sha256": "abcdef0123456789",
        }],
    }))
    rels = mem.storage.get_relations(user_id="adv_user")
    targets = {r.target_id for r in rels if r.source_id == app.id and r.metadata.get("explicit_ref")}
    assert targets == {doc.id}


def test_logic_custom_identity_key_with_revision_binding(make_mem):
    mem = make_mem(identity_keys=["ref"])
    r1 = mem.add(json.dumps({"ref": "acme/dec/40", "revision": "r1", "body": "V1."}))
    r2 = mem.add(json.dumps({"ref": "acme/dec/40", "revision": "r2", "body": "V2."}))
    app = mem.add(json.dumps({
        "ref": "acme/app/40",
        "approved": [{"ref": "acme/dec/40", "revision": "r1"}],
    }))
    rels = mem.storage.get_relations(user_id="adv_user")
    targets = {r.target_id for r in rels if r.source_id == app.id and r.metadata.get("explicit_ref")}
    assert targets == {r1.id}
    assert r2.id not in targets


def test_logic_reverse_ingestion_order_approval_first(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    app = mem.add(json.dumps({
        "record_id": "app/50",
        "approved": [{"source_id": "svc/adr/50", "revision": "r1"}],
    }))
    r1 = mem.add(json.dumps({"source_id": "svc/adr/50", "revision": "r1", "body": "Rev 1."}))
    r2 = mem.add(json.dumps({"source_id": "svc/adr/50", "revision": "r2", "body": "Rev 2."}))

    rels = mem.storage.get_relations(user_id="adv_user")
    targets = {r.target_id for r in rels if r.source_id == app.id and r.metadata.get("explicit_ref")}
    assert targets == {r1.id}
    assert r2.id not in targets


def test_logic_missing_revision_in_approval_links_nothing(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    mem.add(json.dumps({"source_id": "svc/adr/60", "revision": "r1", "body": "Rev 1."}))
    mem.add(json.dumps({"source_id": "svc/adr/60", "revision": "r2", "body": "Rev 2."}))
    app = mem.add(json.dumps({
        "record_id": "app/60",
        "approved": [{"source_id": "svc/adr/60", "revision": "r99"}],
    }))
    rels = mem.storage.get_relations(user_id="adv_user")
    targets = {r.target_id for r in rels if r.source_id == app.id and r.metadata.get("explicit_ref")}
    assert targets == set()


def test_logic_multi_document_approval_array_checks_each_doc_independently(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    a_r1 = mem.add(json.dumps({"source_id": "doc/a", "revision": "r1", "body": "A r1."}))
    a_r2 = mem.add(json.dumps({"source_id": "doc/a", "revision": "r2", "body": "A r2."}))
    b_r2 = mem.add(json.dumps({"source_id": "doc/b", "revision": "r2", "body": "B r2."}))
    b_r3 = mem.add(json.dumps({"source_id": "doc/b", "revision": "r3", "body": "B r3."}))
    app = mem.add(json.dumps({
        "record_id": "app/multi",
        "approved": [
            {"source_id": "doc/a", "revision": "r1"},
            {"source_id": "doc/b", "revision": "r3"},
        ],
    }))
    rels = mem.storage.get_relations(user_id="adv_user")
    targets = {r.target_id for r in rels if r.source_id == app.id and r.metadata.get("explicit_ref")}
    assert targets == {a_r1.id, b_r3.id}
    assert a_r2.id not in targets
    assert b_r2.id not in targets


def test_logic_nested_supersedes_same_source_id_different_revision(make_mem):
    """Critical logical case: approval approves r2 of doc/x and states it supersedes r1 of doc/x."""
    mem = make_mem(identity_keys=["source_id"])
    r1 = mem.add(json.dumps({"source_id": "doc/x", "revision": "r1", "body": "Old version."}))
    r2 = mem.add(json.dumps({"source_id": "doc/x", "revision": "r2", "body": "New approved version."}))
    app = mem.add(json.dumps({
        "record_id": "app/nested-same-id",
        "approved": [
            {
                "source_id": "doc/x",
                "revision": "r2",
                "supersedes": [{"source_id": "doc/x", "revision": "r1"}],
            }
        ],
    }))

    rels = mem.storage.get_relations(user_id="adv_user")
    by_target = {(r.target_id, r.relation_type) for r in rels if r.source_id == app.id and r.metadata.get("explicit_ref")}
    assert (r2.id, RelationType.CAUSAL) in by_target, f"Expected CAUSAL to r2, got {by_target}"
    assert (r1.id, RelationType.SUPERSEDES) in by_target, f"Expected SUPERSEDES to r1, got {by_target}"


def test_logic_numeric_and_whitespace_revision_normalization(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    r1 = mem.add(json.dumps({"source_id": "svc/adr/80", "revision": 1, "body": "Numeric rev 1."}))
    r2 = mem.add(json.dumps({"source_id": "svc/adr/80", "revision": 2, "body": "Numeric rev 2."}))
    app = mem.add(json.dumps({
        "record_id": "app/80",
        "approved": [{"source_id": "svc/adr/80", "revision": " 1 "}],
    }))
    rels = mem.storage.get_relations(user_id="adv_user")
    targets = {r.target_id for r in rels if r.source_id == app.id and r.metadata.get("explicit_ref")}
    assert targets == {r1.id}
    assert r2.id not in targets


def test_logic_proposed_same_source_id_new_revision_never_retires_approved(make_mem):
    mem = make_mem(identity_keys=["source_id"])
    r1 = mem.add(
        json.dumps({"source_id": "svc/adr/90", "revision": "r1", "status": "approved", "body": "Approved r1."}),
        update_existing=True,
    )
    mem.add(
        json.dumps({"source_id": "svc/adr/90", "revision": "r2", "status": "proposed", "body": "Proposed r2."}),
        update_existing=True,
    )
    assert mem.storage.get_memory(r1.id).is_archived is False
    assert mem.storage.get_memory(r1.id).superseded_by is None
