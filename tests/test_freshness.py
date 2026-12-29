import json
import os
import tempfile

from memlite.mcp_server import MemLiteMCPServer
from memlite.provenance import capture_memory_freshness, evaluate_memory_freshness


def test_symbol_hash_ignores_unrelated_edits_and_catches_symbol_change():
    with tempfile.TemporaryDirectory() as tmpdir:
        src = os.path.join(tmpdir, "service.py")
        with open(src, "w", encoding="utf-8") as f:
            f.write(
                "def save_data(x):\n"
                "    return x + 1\n\n"
                "def unrelated():\n"
                "    return 'hello'\n"
            )

        stamp = capture_memory_freshness(["service.py"], ["save_data"], tmpdir)
        assert "service.py" in stamp["file_hashes"]
        assert "service.py::save_data" in stamp["symbol_hashes"]

        # Editing an unrelated function must keep the symbol-scoped memory FRESH
        with open(src, "w", encoding="utf-8") as f:
            f.write(
                "def save_data(x):\n"
                "    return x + 1\n\n"
                "def unrelated():\n"
                "    return 'updated world'\n"
            )
        check_fresh = evaluate_memory_freshness(stamp, tmpdir)
        assert check_fresh["freshness"] == "FRESH"
        assert check_fresh["changed"] == []

        # Editing save_data itself MUST flip status to NEEDS_REVIEW
        with open(src, "w", encoding="utf-8") as f:
            f.write(
                "def save_data(x):\n"
                "    return x * 42\n\n"
                "def unrelated():\n"
                "    return 'updated world'\n"
            )
        check_stale = evaluate_memory_freshness(stamp, tmpdir)
        assert check_stale["freshness"] == "NEEDS_REVIEW"
        assert "service.py::save_data" in check_stale["changed"]


def test_mcp_curate_and_search_stamp_evidence_and_freshness():
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "api.ts")
        with open(target, "w", encoding="utf-8") as f:
            f.write(
                "export function fetchUsers() {\n"
                "  return apiClient.get('/users');\n"
                "}\n"
            )

        server = MemLiteMCPServer(user_id="fresh_user", db_path=os.path.join(tmpdir, "test.db"))
        server.unified_dir = tmpdir

        server.handle_call_tool("curate_memory", {
            "title": "Use apiClient for users",
            "description": "fetchUsers uses apiClient so auth headers stay attached.",
            "category": "Architecture",
            "files": ["api.ts"],
            "symbols": ["fetchUsers"],
            "project": "demo",
            "workspace_root": tmpdir,
        })

        # Default compact=True progressive disclosure index
        compact_res = server.handle_call_tool("search_memory", {
            "query": "fetchUsers apiClient",
            "k": 3,
            "workspace_root": tmpdir,
        })
        compact_payload = json.loads(compact_res["content"][0]["text"])
        assert compact_payload["mode"] == "compact"
        hit = compact_payload["results"][0]
        assert hit["freshness"] == "FRESH"
        assert hit["evidence"] == "verified"
        assert hit["title"] == "Use apiClient for users"
        assert "description" not in hit

        # Unfold full details with get_memories
        full_res = server.handle_call_tool("get_memories", {
            "ids": [hit["id"]],
            "workspace_root": tmpdir,
        })
        full_payload = json.loads(full_res["content"][0]["text"])
        assert len(full_payload["memories"]) == 1
        assert "auth headers" in full_payload["memories"][0]["description"]
        assert full_payload["memories"][0]["freshness"] == "FRESH"

        # Now change fetchUsers body on disk
        with open(target, "w", encoding="utf-8") as f:
            f.write(
                "export function fetchUsers() {\n"
                "  return apiClient.get('/v2/users');\n"
                "}\n"
            )

        res2 = server.handle_call_tool("search_memory", {
            "query": "fetchUsers apiClient",
            "k": 3,
            "compact": False,
            "workspace_root": tmpdir,
        })
        payload2 = json.loads(res2["content"][0]["text"])
        assert payload2["details"][0]["freshness"] == "NEEDS_REVIEW"
        assert "api.ts::fetchUsers" in payload2["details"][0]["changed_targets"]
