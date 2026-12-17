import json
import os
import tempfile

from memlite.bridge import MemLiteBridge
from memlite.config import MemLiteConfig
from memlite.mcp_server import MemLiteMCPServer


def test_coding_decay_multipliers():
    cfg = MemLiteConfig()
    assert cfg.get_decay_rate("Invariant") == 0.0
    assert cfg.get_decay_rate("Architecture") == 0.0
    assert cfg.get_decay_rate("BugFix") < cfg.get_decay_rate("General")
    assert cfg.get_decay_rate("EpisodicChat") > cfg.get_decay_rate("General")


def test_bridge_ingest_dedup_search_and_migrate():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test_bridge.db")
        bridge = MemLiteBridge(user_id="test_user", db_path=db_path)

        ping_res = bridge.dispatch("ping", {})
        assert ping_res["ok"] is True

        # Ingest a coding decision
        res1 = bridge.dispatch("ingest_step", {
            "stepKey": "conv1_1",
            "question": "Why did we switch to atomic rename?",
            "answer": "Windows NTFS file locks caused tmp file leaks in database.ts",
            "project": "memlite",
            "contextType": "decision",
            "filesTouched": ["memlite-extension/src/database.ts"],
            "symbols": ["save", "cleanupOrphanedTempFiles"],
            "conversationId": "conv1",
        })
        assert res1["status"] == "indexed"
        assert res1["category"] == "CodeDecision"

        # Duplicate stepKey should be skipped
        res_dup = bridge.dispatch("ingest_step", {
            "stepKey": "conv1_1",
            "question": "Why did we switch to atomic rename?",
            "answer": "Duplicate",
            "project": "memlite",
            "contextType": "decision",
        })
        assert res_dup["status"] == "duplicate"

        # Search by 1-hop imported file path
        search_res = bridge.dispatch("search_context", {
            "query": "atomic rename",
            "filePaths": ["memlite-extension/src/database.ts"],
            "project": "memlite",
            "k": 4,
        })
        assert len(search_res["results"]) >= 1
        assert "database.ts" in search_res["results"][0]["content"] or "atomic rename" in search_res["results"][0]["content"]

        # Test legacy JSON migration idempotency
        json_path = os.path.join(tmpdir, "memlite_db.json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump({
                "nodes": [
                    {
                        "id": "n1",
                        "question": "Add FTS5 search",
                        "answer": "Unified SQLite storage in memlite.db",
                        "project": "memlite",
                        "contextType": "code_change",
                        "filesTouched": ["memlite/storage.py"],
                        "symbols": ["SQLiteStorage"],
                        "conversationId": "conv2",
                        "stepIndex": 1,
                    },
                    {
                        "id": "n2",
                        "question": "ok",
                        "answer": "sure",
                        "project": "memlite",
                        "contextType": "discussion",
                    },
                ]
            }, f)

        mig1 = bridge.dispatch("migrate_json", {"jsonPath": json_path, "limit": 10})
        assert mig1["migrated"] == 1
        mig2 = bridge.dispatch("migrate_json", {"jsonPath": json_path, "limit": 10})
        assert mig2["migrated"] == 0

        # Raw discussion should be skipped
        skip_res = bridge.dispatch("ingest_step", {
            "stepKey": "conv_chat_1",
            "question": "ok thanks",
            "answer": "you are welcome",
            "contextType": "discussion",
        })
        assert skip_res["status"] == "skipped"

        # Curated fact + supersession
        c1 = bridge.dispatch("curate_fact", {
            "fact": "Use Ctrl+Alt+M shortcut for scoped context",
            "category": "CodeDecision",
            "files": ["memlite-extension/package.json"],
            "symbols": ["copyScopedContext"],
            "project": "memlite",
            "stepKey": "curated_1",
        })
        assert c1["status"] == "curated"

        c2 = bridge.dispatch("curate_fact", {
            "fact": "Switched scoped context shortcut to Alt+Shift+M to avoid Windows AltGr conflicts",
            "category": "BugFix",
            "files": ["memlite-extension/package.json"],
            "symbols": ["copyScopedContext"],
            "project": "memlite",
            "stepKey": "curated_2",
            "supersedesId": c1["id"],
        })
        assert c2["status"] == "curated"

        with bridge.memory.storage._conn() as conn:
            old_row = conn.execute("SELECT is_archived, superseded_by FROM memories WHERE id = ?", (c1["id"],)).fetchone()
            assert old_row["is_archived"] == 1
            assert old_row["superseded_by"] == c2["id"]


def test_mcp_curate_memory_with_metadata_and_sync():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "mcp_test.db")
        server = MemLiteMCPServer(user_id="mcp_user", db_path=db_path)
        server.unified_dir = tmpdir

        json_db_path = os.path.join(tmpdir, "memlite_db.json")
        with open(json_db_path, "w", encoding="utf-8") as f:
            json.dump({"nodes": [], "relationships": [], "invariants": [], "fileActions": []}, f)

        resp = server.handle_call_tool("curate_memory", {
            "title": "Unified SQLite Bridge",
            "description": "Routed IDE transcripts into memlite.db via stdio JSON-RPC so MCP and extension share one brain.",
            "category": "Architecture",
            "files": ["memlite/bridge.py", "memlite-extension/src/pythonBridge.ts"],
            "symbols": ["MemLiteBridge", "PythonBridgeClient"],
            "tags": ["sqlite", "bridge"],
            "project": "memlite",
        })
        assert "Unified SQLite Bridge" in resp["content"][0]["text"]

        with open(json_db_path, "r", encoding="utf-8") as f:
            synced = json.load(f)
        assert len(synced["nodes"]) == 1
        node = synced["nodes"][0]
        assert node["question"] == "Unified SQLite Bridge"
        assert "stdio JSON-RPC" in node["answer"]
        assert "memlite/bridge.py" in node["filesTouched"]
        assert "MemLiteBridge" in node["symbols"]
        assert "curated" in node["tags"]


