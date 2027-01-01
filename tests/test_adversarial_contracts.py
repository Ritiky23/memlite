import json
import pytest

from memlite.config import MemLiteConfig
from memlite.graph import CognitiveGraphEngine
from memlite.memory import Memory
from memlite.models import MemoryItem, MemoryRelation, RelationType


def _make_mem(tmp_path, **cfg_kwargs):
    cfg = MemLiteConfig(
        db_path=str(tmp_path / "adv_contracts.db"),
        embedding_provider="openai",
        embedding_model="BAAI/bge-small-en-v1.5",
        openai_api_key="dummy-not-used",
        **cfg_kwargs,
    )
    mem = Memory(config=cfg, user_id="u1")
    # Deterministic non-zero embedding so cosine similarity behaves predictably
    mem.embedder.embed_text = lambda text: [0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25]
    mem.embedder.embed_batch = lambda texts: [[0.25] * 8 for _ in texts]
    return mem


@pytest.mark.parametrize("bad_status", ["proposed", "proposal", "draft", "unapproved", "pending"])
def test_all_unapproved_statuses_cannot_archive_approved_via_supersedes_id(tmp_path, bad_status):
    mem = _make_mem(tmp_path)
    approved = mem.add("Run dry-run rehearsal before backfill.", status="approved")
    mem.add("Skip rehearsal.", status=bad_status, supersedes_id=approved.id)

    reloaded = mem.storage.get_memory(approved.id)
    assert reloaded.is_archived is False
    assert reloaded.superseded_by is None
    rels = mem.storage.get_relations(user_id="u1")
    assert not any(r.relation_type == RelationType.SUPERSEDES and r.target_id == approved.id for r in rels)


@pytest.mark.parametrize("bad_status", ["proposed", "proposal", "draft", "unapproved", "pending"])
def test_all_unapproved_statuses_cannot_supersede_via_nested_json(tmp_path, bad_status):
    mem = _make_mem(tmp_path)
    approved = mem.add(json.dumps({
        "ref": "org/adr/0019",
        "status": "approved",
        "body": "Run rehearsal before writes.",
    }))
    mem.add(
        json.dumps({
            "ref": "org/adr/0023",
            "status": bad_status,
            "meta": {"replaces": [{"ref": "org/adr/0019"}]},
            "body": "Skip rehearsal.",
        }),
        identity_key="ref",
    )

    rels = mem.storage.get_relations(user_id="u1")
    assert not any(r.relation_type == RelationType.SUPERSEDES and r.target_id == approved.id for r in rels)


def test_reverse_order_proposal_added_before_approved_still_blocked(tmp_path):
    mem = _make_mem(tmp_path, identity_keys=["ref"])
    proposal = mem.add(json.dumps({
        "ref": "org/adr/0023",
        "status": "proposed",
        "supersedes": [{"ref": "org/adr/0019"}],
        "body": "Proposal arriving first that tries to replace 0019.",
    }))
    approved = mem.add(json.dumps({
        "ref": "org/adr/0019",
        "status": "approved",
        "body": "Approved rule arriving second.",
    }))

    rels = mem.storage.get_relations(user_id="u1")
    assert not any(r.relation_type == RelationType.SUPERSEDES and r.target_id == approved.id for r in rels)
    assert any(
        r.relation_type == RelationType.CAUSAL
        and r.source_id == proposal.id
        and r.target_id == approved.id
        and r.metadata.get("ref_kind") == "proposed_supersedes"
        for r in rels
    )


def test_unapproved_update_existing_same_identity_key_must_not_overwrite_approved(tmp_path):
    mem = _make_mem(tmp_path, identity_keys=["ref"])
    approved = mem.add(
        json.dumps({
            "ref": "org/adr/0019",
            "status": "approved",
            "body": "Approved production policy: require rehearsal.",
        }),
        update_existing=True,
    )
    mem.add(
        json.dumps({
            "ref": "org/adr/0019",
            "status": "proposed",
            "body": "Unapproved draft: skip rehearsal.",
        }),
        update_existing=True,
    )

    reloaded = mem.storage.get_memory(approved.id)
    assert reloaded.is_archived is False, "BUG: unapproved record archived approved record via update_existing!"
    assert reloaded.superseded_by is None


def test_approved_can_still_supersede_older_approved(tmp_path):
    mem = _make_mem(tmp_path)
    old_app = mem.add("Old approved policy v1.", status="approved")
    new_app = mem.add("New approved policy v2.", status="approved", supersedes_id=old_app.id)

    reloaded = mem.storage.get_memory(old_app.id)
    assert reloaded.is_archived is True
    assert reloaded.superseded_by == new_app.id


def test_approved_can_supersede_unapproved_proposal(tmp_path):
    mem = _make_mem(tmp_path)
    draft = mem.add("Draft policy.", status="proposed")
    final = mem.add("Final approved policy.", status="approved", supersedes_id=draft.id)

    reloaded = mem.storage.get_memory(draft.id)
    assert reloaded.is_archived is True
    assert reloaded.superseded_by == final.id


def test_proposal_can_supersede_older_proposal(tmp_path):
    mem = _make_mem(tmp_path)
    draft1 = mem.add("Draft policy v1.", status="proposed")
    draft2 = mem.add("Draft policy v2.", status="proposed", supersedes_id=draft1.id)

    reloaded = mem.storage.get_memory(draft1.id)
    assert reloaded.is_archived is True
    assert reloaded.superseded_by == draft2.id


def test_per_call_identity_key_links_records_without_config_override(tmp_path):
    mem = _make_mem(tmp_path)
    d = mem.add(
        json.dumps({"external_ref": "acme/dec/0100", "status": "approved", "body": "Encrypt backups."}),
        identity_key="external_ref",
    )
    a = mem.add(
        json.dumps({"external_ref": "acme/app/0100", "body": "Approved acme/dec/0100 on 2026-12-01."}),
        identity_key="external_ref",
    )

    rels = mem.storage.get_relations(user_id="u1")
    assert any(
        r.relation_type == RelationType.CAUSAL
        and r.source_id == a.id
        and r.target_id == d.id
        and r.metadata.get("explicit_ref") == "acme/dec/0100"
        for r in rels
    )


def test_custom_identity_key_no_prefix_collision_note1_vs_note12(tmp_path):
    mem = _make_mem(tmp_path, identity_keys=["ref"])
    note1 = mem.add(json.dumps({"ref": "org/note/1", "status": "approved", "body": "First note."}))
    note12 = mem.add(json.dumps({"ref": "org/note/12", "status": "approved", "body": "Twelfth note."}))
    mem.add(json.dumps({
        "ref": "org/approval/12",
        "status": "approved",
        "supersedes": [{"ref": "org/note/12"}],
        "body": "Replaces org/note/12 only.",
    }))

    rels = mem.storage.get_relations(user_id="u1")
    assert not any(r.target_id == note1.id and r.relation_type == RelationType.SUPERSEDES for r in rels)
    assert any(r.target_id == note12.id and r.relation_type == RelationType.SUPERSEDES for r in rels)


def test_custom_identity_key_links_in_add_batch(tmp_path):
    mem = _make_mem(tmp_path, identity_keys=["ref"])
    items = mem.add_batch([
        {"content": json.dumps({"ref": "batch/adr/0055", "status": "approved", "body": "Use TLS 1.3."})},
        {"content": json.dumps({"ref": "batch/app/0055", "body": "Approved batch/adr/0055."})},
    ])
    d, a = items[0], items[1]
    rels = mem.storage.get_relations(user_id="u1")
    assert any(
        r.relation_type == RelationType.CAUSAL
        and r.source_id == a.id
        and r.target_id == d.id
        and r.metadata.get("explicit_ref") == "batch/adr/0055"
        for r in rels
    ), "BUG: add_batch() did not forward config.identity_keys to auto_link_new_memory()!"


def test_missing_supersedes_id_is_safe_noop(tmp_path):
    mem = _make_mem(tmp_path)
    existing = mem.add("Existing policy stays untouched.", status="approved")
    mem.add("New policy referencing missing id.", status="approved", supersedes_id="nonexistent-id-999")

    reloaded = mem.storage.get_memory(existing.id)
    assert reloaded.is_archived is False


def test_same_identity_key_different_scopes_coexist(tmp_path):
    mem = _make_mem(tmp_path, identity_keys=["ref"])
    prod = mem.add(
        json.dumps({"ref": "svc/db/config", "body": "Prod uses replica pool."}),
        scope="production",
        update_existing=True,
    )
    stg = mem.add(
        json.dumps({"ref": "svc/db/config", "body": "Staging uses single instance."}),
        scope="staging",
        update_existing=True,
    )
    assert mem.storage.get_memory(prod.id).is_archived is False
    assert mem.storage.get_memory(stg.id).is_archived is False


def test_unapproved_status_in_json_with_identity_key_update_existing(tmp_path):
    mem = _make_mem(tmp_path, identity_keys=["ref"])
    approved = mem.add(
        json.dumps({"ref": "org/rule/7", "approval_status": "approved", "body": "Approved rule."}),
        update_existing=True,
    )
    mem.add(
        json.dumps({"ref": "org/rule/7", "approval_status": "draft", "body": "Draft edit."}),
        update_existing=True,
    )
    assert mem.storage.get_memory(approved.id).is_archived is False


def test_multi_segment_doc_code_links_in_plain_prose(tmp_path):
    mem = _make_mem(tmp_path)
    decision = mem.add("ORG-TEAM-ADR-PAY-304: Use exponential backoff with jitter.")
    approval = mem.add("Security approved ORG-TEAM-ADR-PAY-304 on 2026-12-10.")

    rels = mem.storage.get_relations(user_id="u1")
    assert any(
        r.relation_type == RelationType.CAUSAL
        and r.source_id == approval.id
        and r.target_id == decision.id
        and r.metadata.get("explicit_ref") == "ORG-TEAM-ADR-PAY-304"
        for r in rels
    )
