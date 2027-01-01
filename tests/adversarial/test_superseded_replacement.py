import json
from memlite.models import MemoryRelation, RelationType


def test_direct_supersedes_promotes_active_successor_on_legacy_query(make_mem):
    """Query matches OLD record's legacy wording; active NEW record must rank #1."""
    mem = make_mem(identity_keys=["source_id"])
    old = mem.add(
        "Legacy deployment uses manual SSH copy onto shared EC2 boxes.",
        status="superseded",
        metadata={"source_id": "dep/old"},
    )
    new = mem.add(
        "Current deployment runs distroless containers on ECS Fargate.",
        status="approved",
        supersedes_id=old.id,
        metadata={"source_id": "dep/new"},
    )
    # Also add an unlinked look-alike containing the legacy words
    mem.add(
        "Manual SSH copy checklist for legacy EC2 sandbox debugging.",
        status="active",
        metadata={"source_id": "dep/distractor"},
    )
    # Un-archive old so we test active-search demotion + replacement resolution
    # when old is still present in active storage with a SUPERSEDES edge.
    import sqlite3
    with sqlite3.connect(mem.config.db_path) as conn:
        conn.execute("UPDATE memories SET is_archived = 0 WHERE id = ?", (old.id,))
        conn.commit()
    mem.retriever.invalidate_cache("adv_user")

    res = mem.search("manual SSH copy onto shared EC2 boxes", k=3, reinforce_hebbian=False)
    ids = [d["metadata"]["source_id"] for d in res["details"]]
    assert ids[0] == "dep/new", f"Expected active successor dep/new at #1, got {ids}"


def test_bridge_approval_record_promotes_approved_and_approval_pair(make_mem):
    """Generic bridge (not Tidewater): approval links SUPERSEDES->old and CAUSAL->new."""
    mem = make_mem(identity_keys=["ref"])
    old = mem.add(json.dumps({
        "ref": "acme/pol/01",
        "body": "Run payroll exports synchronously on the primary web worker.",
    }))
    new = mem.add(json.dumps({
        "ref": "acme/pol/02",
        "status": "approved",
        "body": "Enqueue payroll exports on the dedicated async billing queue.",
    }))
    mem.add(json.dumps({
        "ref": "acme/pol/99",
        "body": "Notes about running payroll exports synchronously on web workers for dev testing.",
    }))
    app = mem.add(json.dumps({
        "ref": "acme/appr/02",
        "approved": [{"ref": "acme/pol/02", "supersedes": [{"ref": "acme/pol/01"}]}],
        "body": "Finance lead signed off on acme/pol/02 replacing acme/pol/01.",
    }))

    res = mem.search("Run payroll exports synchronously on the primary web worker", k=2, reinforce_hebbian=False)
    ids = [d["id"] for d in res["details"]]
    assert ids[0] == new.id, f"Expected new policy at #1, got {ids}"
    assert ids[1] == app.id, f"Expected approval record at #2, got {ids}"


def test_multihop_chain_A_to_B_to_C_to_D_resolves_to_D(make_mem):
    """Query matches oldest version A in a 4-step chain; must resolve to active tip D."""
    mem = make_mem(identity_keys=["source_id"])
    a = mem.add("v1 legacy retry: retry immediately 10 times with zero delay.", metadata={"source_id": "pay/v1"})
    b = mem.add("v2 retry: linear 2 second delay up to 5 attempts.", metadata={"source_id": "pay/v2"})
    c = mem.add("v3 retry: exponential backoff up to 4 attempts.", metadata={"source_id": "pay/v3"})
    d = mem.add("v4 retry: capped 3 attempts with jitter and manual review queue.", status="approved", metadata={"source_id": "pay/v4"})
    mem.add("Old note mentioning retry immediately 10 times with zero delay.", metadata={"source_id": "pay/noise"})

    # Keep all 4 unarchived with SUPERSEDES edges b->a, c->b, d->c
    for src, dst in ((b, a), (c, b), (d, c)):
        mem.storage.add_relation(MemoryRelation(
            user_id="adv_user",
            source_id=src.id,
            target_id=dst.id,
            relation_type=RelationType.SUPERSEDES,
            weight=1.0,
            confidence=1.0,
        ))
    mem.retriever.invalidate_cache("adv_user")

    res = mem.search("v1 legacy retry: retry immediately 10 times with zero delay", k=3, reinforce_hebbian=False)
    ids = [x["metadata"]["source_id"] for x in res["details"]]
    assert ids[0] == "pay/v4", f"BUG: chain A->B->C->D did not resolve to tip pay/v4, got {ids}"


def test_unapproved_replacement_never_promoted(make_mem):
    """If the only SUPERSEDES source is unapproved/proposed, never promote it."""
    mem = make_mem(identity_keys=["source_id"])
    old = mem.add("Approved database backup rule: run hourly PITR.", status="approved", metadata={"source_id": "bak/v1"})
    draft = mem.add("Draft proposal: skip backups on weekends.", status="proposed", metadata={"source_id": "bak/draft"})
    mem.storage.add_relation(MemoryRelation(
        user_id="adv_user",
        source_id=draft.id,
        target_id=old.id,
        relation_type=RelationType.SUPERSEDES,
        weight=1.0,
        confidence=1.0,
    ))
    mem.retriever.invalidate_cache("adv_user")

    res = mem.search("database backup rule hourly PITR", k=2, reinforce_hebbian=False)
    ids = [x["metadata"]["source_id"] for x in res["details"]]
    assert ids[0] == "bak/v1", f"Unapproved draft must NOT replace bak/v1, got {ids}"


def test_cycle_in_supersedes_graph_does_not_hang(make_mem):
    """A <-> B SUPERSEDES cycle must terminate safely."""
    mem = make_mem(identity_keys=["source_id"])
    a = mem.add("Alpha config uses timeout 30s.", metadata={"source_id": "cyc/a"})
    b = mem.add("Beta config uses timeout 60s.", metadata={"source_id": "cyc/b"})
    mem.storage.add_relation(MemoryRelation(
        user_id="adv_user", source_id=b.id, target_id=a.id, relation_type=RelationType.SUPERSEDES, weight=1.0, confidence=1.0
    ))
    mem.storage.add_relation(MemoryRelation(
        user_id="adv_user", source_id=a.id, target_id=b.id, relation_type=RelationType.SUPERSEDES, weight=1.0, confidence=1.0
    ))
    mem.retriever.invalidate_cache("adv_user")

    res = mem.search("Alpha config timeout 30s", k=2, reinforce_hebbian=False)
    assert len(res["details"]) == 2


def test_unrelated_active_query_is_not_hijacked_by_supersedes_rule(make_mem):
    """When top raw match is an active unrelated record, never promote a random successor."""
    mem = make_mem(identity_keys=["source_id"])
    old = mem.add("Old logging format used plain text.", metadata={"source_id": "log/old"})
    new = mem.add("New logging format uses structured JSON.", status="approved", metadata={"source_id": "log/new"})
    mem.storage.add_relation(MemoryRelation(
        user_id="adv_user", source_id=new.id, target_id=old.id, relation_type=RelationType.SUPERSEDES, weight=1.0, confidence=1.0
    ))
    mem.add("Pagination endpoints return maximum 200 items per cursor page.", metadata={"source_id": "api/page"})
    mem.retriever.invalidate_cache("adv_user")

    res = mem.search("maximum items per cursor page pagination", k=2, reinforce_hebbian=False)
    ids = [x["metadata"]["source_id"] for x in res["details"]]
    assert ids[0] == "api/page", f"Active query hijacked! Got {ids}"


def test_category_filter_respects_boundary_no_cross_category_injection(make_mem):
    """A successor in a different category must not leak past a category filter."""
    mem = make_mem(identity_keys=["source_id"])
    old = mem.add("Old caching uses Redis TTL 60s.", category="Architecture", metadata={"source_id": "cache/old"})
    new = mem.add("New caching uses Memcached TTL 120s.", category="Workaround", metadata={"source_id": "cache/new"})
    mem.storage.add_relation(MemoryRelation(
        user_id="adv_user", source_id=new.id, target_id=old.id, relation_type=RelationType.SUPERSEDES, weight=1.0, confidence=1.0
    ))
    mem.retriever.invalidate_cache("adv_user")

    res = mem.search("caching Redis TTL 60s", category="Architecture", k=3, reinforce_hebbian=False)
    cats = [x["category"] for x in res["details"]]
    assert all(c == "Architecture" for c in cats), f"Category filter leaked: {cats}"


def test_metadata_filter_still_follows_hidden_superseded_replacement_link(make_mem):
    """Jonah's scenario: filtering status='approved' hides old superseded record,
    but BFS must still follow old -> bridge/approval -> new and return ONLY approved items."""
    mem = make_mem(identity_keys=["source_id"])
    old = mem.add(json.dumps({
        "source_id": "ops/pol/01",
        "body": "Legacy nightly job writes directly to ledger rows without rehearsal.",
    }))
    new = mem.add(
        json.dumps({
            "source_id": "ops/pol/02",
            "status": "approved",
            "body": "Run dry-run verification before any ledger update.",
        }),
        status="approved",
    )
    # Distractor marked approved with words matching the old policy
    mem.add(
        json.dumps({
            "source_id": "ops/pol/99",
            "status": "approved",
            "body": "Legacy nightly job notes about writing directly to ledger rows.",
        }),
        status="approved",
    )
    # Bridge approval record WITHOUT metadata status='approved'
    mem.add(json.dumps({
        "source_id": "ops/appr/02",
        "approved": [{"source_id": "ops/pol/02", "supersedes": [{"source_id": "ops/pol/01"}]}],
        "body": "Lead approved ops/pol/02 replacing ops/pol/01.",
    }))

    res = mem.search(
        "Legacy nightly job writes directly to ledger rows without rehearsal",
        metadata_filters={"status": "approved"},
        k=3,
        reinforce_hebbian=False,
    )
    ids = [d["id"] for d in res["details"]]
    assert old.id not in ids, "Filtered-out superseded record must NOT be returned"
    assert all(d["status"] == "approved" for d in res["details"])
    assert ids[0] == new.id, f"Expected approved successor {new.id} at #1, got {ids}"
