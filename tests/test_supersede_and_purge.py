import json
import os
import tempfile
import numpy as np

from memlite.config import MemLiteConfig
from memlite.memory import Memory
from memlite.models import MemoryItem
from memlite.storage import SQLiteStorage


def _make_memory(db_path: str) -> Memory:
    return Memory(user_id="supersede_test", config=MemLiteConfig(db_path=db_path))


def test_should_supersede_keeps_distinct_json_records():
    # Two distinct JSON decisions on the same project whose embeddings clear 0.85
    old_item = MemoryItem(
        user_id="u",
        category="Project",
        content=json.dumps({"key": "auth_session_store", "decision": "Use Redis for sessions"}),
    )
    new_item = MemoryItem(
        user_id="u",
        category="Project",
        content=json.dumps({"key": "billing_webhook_retry", "decision": "Use exponential backoff"}),
    )
    assert Memory._should_supersede(new_item, old_item, sim=0.89) is False
    # Even near-identical similarity must not collapse distinct explicit keys
    assert Memory._should_supersede(new_item, old_item, sim=0.96) is False


def test_should_supersede_same_json_key_replaces():
    old_item = MemoryItem(
        user_id="u",
        category="Project",
        content=json.dumps({"key": "auth_session_store", "decision": "Use Redis"}),
    )
    new_item = MemoryItem(
        user_id="u",
        category="Project",
        content=json.dumps({"key": "auth_session_store", "decision": "Use Postgres"}),
    )
    assert Memory._should_supersede(new_item, old_item, sim=0.60) is True


def test_should_supersede_explicit_supersedes_id():
    old_item = MemoryItem(user_id="u", category="Project", content="Old decision")
    new_item = MemoryItem(
        user_id="u",
        category="Architecture",
        content="Replacement decision",
        metadata={"supersedes_id": old_item.id},
    )
    assert Memory._should_supersede(new_item, old_item, sim=0.10) is True


def test_should_supersede_prose_requires_signal_or_high_sim():
    old_item = MemoryItem(user_id="u", category="Preference", content="User prefers dark mode theme")
    sibling = MemoryItem(user_id="u", category="Preference", content="User likes monospace editor fonts")
    update = MemoryItem(user_id="u", category="Preference", content="User switched to light mode theme")

    assert Memory._should_supersede(sibling, old_item, sim=0.86) is False
    assert Memory._should_supersede(update, old_item, sim=0.84) is True
    assert Memory._should_supersede(sibling, old_item, sim=0.93) is True


def test_compatible_preferences_coexist():
    pref_a = MemoryItem(
        user_id="u",
        category="Preference",
        content="User prefers concise answers with a direct recommendation.",
    )
    pref_b = MemoryItem(
        user_id="u",
        category="Preference",
        content="User prefers exact corrected code when debugging Python.",
    )
    assert Memory._should_supersede(pref_b, pref_a, sim=0.86) is False


def test_explicit_preference_change_supersedes():
    old_pref = MemoryItem(
        user_id="u",
        category="Preference",
        content="User prefers concise answers with a direct recommendation.",
    )
    new_pref = MemoryItem(
        user_id="u",
        category="Preference",
        content="User switched to detailed step-by-step explanations instead of concise answers.",
    )
    assert Memory._should_supersede(new_pref, old_pref, sim=0.84) is True


def test_caller_configurable_identity_keys():
    old_item = MemoryItem(
        user_id="u",
        category="Project",
        content=json.dumps({"ref": "adr-100", "body": "Use Redis for caching."}),
    )
    new_item = MemoryItem(
        user_id="u",
        category="Project",
        content=json.dumps({"ref": "adr-101", "body": "Use Postgres for durable storage."}),
    )
    # Without configuring 'ref', distinct records fall back to similarity
    assert Memory._should_supersede(new_item, old_item, sim=0.95) is True
    # With caller-supplied identity_keys=['ref'], distinct refs never supersede each other
    assert Memory._should_supersede(new_item, old_item, sim=0.95, identity_keys=["ref"]) is False


def test_graph_supersedes_ref_classification():
    from memlite.graph import CognitiveGraphEngine
    from memlite.models import RelationType

    approval_json = json.dumps({
        "record_id": "appr-1",
        "approved": [{"source_id": "org/adr/0019", "supersedes": [{"source_id": "org/adr/0007"}]}],
    })
    assert CognitiveGraphEngine._classify_id_reference(approval_json, "org/adr/0019") == RelationType.CAUSAL
    assert CognitiveGraphEngine._classify_id_reference(approval_json, "org/adr/0007") == RelationType.SUPERSEDES


def test_explicit_write_contracts_scope_status_supersedes():
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        mem = _make_memory(db_path)

        # 1. Explicit scope prevents overwrites even under update_existing=True
        prod = mem.add(
            "Service uses Postgres.",
            category="Project",
            scope="production",
            status="approved",
            approved_by="platform-lead",
            update_existing=True,
        )
        staging = mem.add(
            "Service uses SQLite.",
            category="Project",
            scope="staging",
            status="active",
            update_existing=True,
        )
        assert prod.metadata["approved_by"] == "platform-lead"
        assert prod.metadata["status"] == "approved"
        assert prod.metadata["scope"] == "production"
        active_ids = {m.id for m in mem.get_all()}
        assert prod.id in active_ids and staging.id in active_ids

        # 2. Explicit supersedes_id retires target EVEN when update_existing=False
        replacement = mem.add(
            "Service migrated to CockroachDB.",
            category="Project",
            scope="production",
            status="approved",
            supersedes_id=prod.id,
            update_existing=False,
        )
        old_row = mem.storage.get_memory(prod.id)
        assert old_row.is_archived is True
        assert old_row.superseded_by == replacement.id

        # 3. Proposed record keeps explicit status for retrieval demotion
        proposal = mem.add(
            "Maybe switch to MySQL.",
            category="Project",
            status="proposed",
            update_existing=False,
        )
        assert proposal.metadata["status"] == "proposed"
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = db_path + suffix
            if os.path.exists(p):
                os.remove(p)


def test_delete_purges_content_from_sqlite_and_wal_files():
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    secret_marker = "SECRET_UNIQUE_TOKEN_DELETE_CHECK_987654"
    try:
        storage = SQLiteStorage(db_path)
        item = MemoryItem(
            user_id="u",
            category="Project",
            content=f"Architectural note containing {secret_marker}",
            embedding=np.ones(8, dtype=np.float32).tolist(),
        )
        storage.add_memory(item)

        # Sanity check: marker is physically present before delete
        raw_before = open(db_path, "rb").read()
        wal_path = db_path + "-wal"
        if os.path.exists(wal_path):
            raw_before += open(wal_path, "rb").read()
        assert secret_marker.encode("utf-8") in raw_before

        # Delete with purge=True (default)
        storage.delete_memory(item.id)
        assert storage.get_memory(item.id) is None

        # Marker must be completely absent from both .db and -wal
        raw_after = open(db_path, "rb").read()
        if os.path.exists(wal_path):
            raw_after += open(wal_path, "rb").read()
        assert secret_marker.encode("utf-8") not in raw_after
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = db_path + suffix
            if os.path.exists(p):
                os.remove(p)
