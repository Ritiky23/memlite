import sys
import os
import json
import logging
from typing import Dict, Any, Optional
from memlite.memory import Memory
from memlite.invariants import InvariantsLedger
from memlite.provenance import ProvenanceTracker, capture_memory_freshness, evaluate_memory_freshness

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stderr)
logger = logging.getLogger("memlite-mcp")

class MemLiteMCPServer:
    """
    Standard Model Context Protocol (MCP) server for MemLite with Cognitive Knowledge Graph.
    Communicates via JSON-RPC 2.0 over standard I/O (stdin/stdout).
    Compatible with Claude Desktop, Cursor, Antigravity, and other MCP clients.
    """
    def __init__(self, user_id: str = "default_user", db_path: Optional[str] = None):
        kwargs = {}
        if db_path:
            kwargs["db_path"] = db_path
        self.memory = Memory(user_id=user_id, **kwargs)
        self.user_id = user_id

        # Determine storage directory for invariants and provenance in unified ~/.memlite
        home_dir = os.path.expanduser("~")
        self.unified_dir = os.path.join(home_dir, ".memlite")
        os.makedirs(self.unified_dir, exist_ok=True)
        self.invariants = InvariantsLedger(os.path.join(self.unified_dir, "invariants.json"))
        self.provenance = ProvenanceTracker(os.path.join(self.unified_dir, "provenance.json"))

    def _sync_invariant_to_extension_db(self, rule: Any, reason: str = ""):
        """Sync invariant rule changes directly into ~/.memlite/memlite_db.json for the VS Code extension."""
        db_json_path = os.path.join(self.unified_dir, "memlite_db.json")
        if not os.path.exists(db_json_path):
            return
        try:
            with open(db_json_path, "r", encoding="utf-8") as f:
                db_data = json.load(f)
            if "invariants" not in db_data or not isinstance(db_data["invariants"], list):
                db_data["invariants"] = []

            existing_idx = next((i for i, inv in enumerate(db_data["invariants"]) if inv.get("id") == rule.id), -1)
            rule_dict = {
                "id": rule.id,
                "ruleType": getattr(rule, "rule_type", "NEGATIVE_CONSTRAINT"),
                "content": rule.content,
                "scope": getattr(rule, "scope", "global"),
                "status": getattr(rule, "status", "ACTIVE"),
                "createdAt": getattr(rule, "created_at", "")
            }
            if hasattr(rule, "superseded_by") and rule.superseded_by:
                rule_dict["supersededBy"] = rule.superseded_by
            if reason:
                rule_dict["revokedReason"] = reason

            if existing_idx != -1:
                db_data["invariants"][existing_idx] = rule_dict
            else:
                db_data["invariants"].append(rule_dict)

            tmp_path = f"{db_json_path}.inv.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(db_data, f, separators=(",", ":"))
            os.replace(tmp_path, db_json_path)
        except Exception as e:
            logger.warning(f"Could not sync invariant to memlite_db.json: {e}")

    def _sync_curated_memory_to_extension_db(
        self,
        mem_id: str,
        title: str,
        description: str,
        category: str,
        project: str,
        files: list,
        symbols: list,
        tags: list,
    ):
        """Sync curated memory with clean title & description into ~/.memlite/memlite_db.json for CodeLens/Hover/Graph."""
        db_json_path = os.path.join(self.unified_dir, "memlite_db.json")
        if not os.path.exists(db_json_path):
            return
        try:
            with open(db_json_path, "r", encoding="utf-8") as f:
                db_data = json.load(f)
            if "nodes" not in db_data or not isinstance(db_data["nodes"], list):
                db_data["nodes"] = []

            from datetime import datetime, timezone
            node = {
                "id": mem_id,
                "question": title,
                "answer": description,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "project": project or "ALL",
                "fileRef": files[0] if files else None,
                "filesTouched": files,
                "symbols": symbols,
                "contextType": "decision" if category in ("CodeDecision", "Architecture", "Workaround") else "code_change",
                "tags": list(dict.fromkeys([*tags, "curated"])),
            }
            existing_idx = next((i for i, n in enumerate(db_data["nodes"]) if n.get("id") == mem_id), -1)
            if existing_idx != -1:
                db_data["nodes"][existing_idx] = node
            else:
                db_data["nodes"].append(node)

            tmp_path = f"{db_json_path}.mcp.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(db_data, f, separators=(",", ":"))
            os.replace(tmp_path, db_json_path)
        except Exception as e:
            logger.warning(f"Could not sync curated memory to memlite_db.json: {e}")

    def get_tools_manifest(self) -> list:
        return [
            {
                "name": "curate_memory",
                "description": "Quietly store a crisp, high-signal engineering memory (title, description, category, files, symbols, tags) into memlite.db and the IDE graph. Call this automatically when a conversation produces a lasting bug fix, architectural choice, or workaround; skip casual chat or trivial Q&A.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Short 3-6 word engineering title (e.g. 'Windows AltGr Shortcut Fix')."},
                        "description": {"type": "string", "description": "Crisp 1-2 sentence explanation of what changed and why."},
                        "fact": {"type": "string", "description": "Alias for description (optional)."},
                        "category": {
                            "type": "string",
                            "enum": ["CodeDecision", "BugFix", "Architecture", "Workaround"],
                            "description": "Engineering memory category."
                        },
                        "files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Relevant file paths."
                        },
                        "symbols": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Relevant function/class names."
                        },
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional topic keywords."
                        },
                        "project": {"type": "string", "description": "Project/workspace name."},
                        "evidence": {
                            "type": "string",
                            "enum": ["verified", "inferred"],
                            "description": "Whether this fact is backed by code/files/tests ('verified') or an unverified hypothesis ('inferred')."
                        },
                        "workspace_root": {"type": "string", "description": "Optional workspace root used to stamp git_commit and symbol/file hashes."},
                        "supersedes_id": {"type": "string", "description": "Optional old memory ID superseded by this memory."}
                    },
                    "required": ["title", "description"]
                }
            },
            {
                "name": "add_memory",
                "description": "Store a user fact, preference, project detail, or context into cognitive long-term memory.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "The memory content or fact to store."
                        },
                        "category": {
                            "type": "string",
                            "enum": ["Preference", "Personal", "Skill", "Project", "Temporary", "General"],
                            "description": "Category for the memory."
                        },
                        "importance": {
                            "type": "number",
                            "description": "Importance score between 0.0 and 1.0 (defaults to 0.5)."
                        },
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional tags associated with this memory."
                        },
                        "session_id": {
                            "type": "string",
                            "description": "Optional session identifier for chronological flow."
                        },
                        "update_existing": {
                            "type": "boolean",
                            "description": "If True, supersedes conflicting or older memories and creates a SUPERSEDES edge."
                        },
                        "identity_key": {
                            "type": "string",
                            "description": "Optional identity key name inside JSON/metadata (e.g. 'ref', 'ticket_id') so distinct records never overwrite each other."
                        },
                        "status": {
                            "type": "string",
                            "description": "Optional explicit lifecycle status (e.g. 'active', 'approved', 'proposed', 'draft', 'superseded', 'deprecated')."
                        },
                        "scope": {
                            "type": "string",
                            "description": "Optional explicit scope (e.g. 'production', 'staging', 'analytics', 'global'). Memories with different explicit scopes never overwrite each other."
                        },
                        "supersedes_id": {
                            "type": "string",
                            "description": "Optional memory ID that this record explicitly replaces (creates a SUPERSEDES edge even when update_existing=False)."
                        },
                        "approved_by": {
                            "type": "string",
                            "description": "Optional approver/verifier label (e.g. 'data-steward', 'release-manager')."
                        }
                    },
                    "required": ["content"]
                }
            },
            {
                "name": "search_memory",
                "description": "Search long-term memories using hybrid semantic vector, keyword search, and cognitive spreading activation. Defaults to compact progressive-disclosure index (use get_memories(ids=[...]) to unfold full details).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search query or question."
                        },
                        "k": {
                            "type": "integer",
                            "description": "Number of memories to return (default: 5)."
                        },
                        "category": {
                            "type": "string",
                            "description": "Filter by specific category."
                        },
                        "compact": {
                            "type": "boolean",
                            "description": "Return a token-efficient index (id, title, category, freshness, files) instead of full bodies. Defaults to true."
                        },
                        "workspace_root": {
                            "type": "string",
                            "description": "Optional workspace root used to verify live symbol/file freshness."
                        },
                        "graph_hops": {
                            "type": "integer",
                            "description": "Max associative hops across knowledge graph (default: 1)."
                        },
                        "dedup": {
                            "type": "boolean",
                            "description": "Prune redundant/duplicate memories."
                        }
                    },
                    "required": ["query"]
                }
            },
            {
                "name": "get_memories",
                "description": "Unfold full details and live freshness checks for specific memory IDs returned by compact search_memory.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Memory IDs to fetch full details for."
                        },
                        "workspace_root": {
                            "type": "string",
                            "description": "Optional workspace root used to verify live symbol/file freshness."
                        }
                    },
                    "required": ["ids"]
                }
            },
            {
                "name": "link_memories",
                "description": "Create an explicit cognitive relation edge between two memories (e.g. SIMILAR, ENTITY, CAUSAL, PRECEDES, SUPERSEDES).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "source_id": {
                            "type": "string",
                            "description": "ID of the source memory."
                        },
                        "target_id": {
                            "type": "string",
                            "description": "ID of the target memory."
                        },
                        "relation_type": {
                            "type": "string",
                            "enum": ["SIMILAR", "ENTITY", "TEMPORAL", "CAUSAL", "CONTRADICTS", "SUPERSEDES", "DERIVED_FROM", "PRECEDES", "FOLLOWS", "CO_RECALLED"],
                            "description": "Type of cognitive relationship."
                        },
                        "weight": {
                            "type": "number",
                            "description": "Edge weight (default: 1.0)."
                        },
                        "confidence": {
                            "type": "number",
                            "description": "Edge confidence (default: 1.0)."
                        }
                    },
                    "required": ["source_id", "target_id"]
                }
            },
            {
                "name": "unlink_memories",
                "description": "Remove relation edges between two memories.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "source_id": {
                            "type": "string",
                            "description": "ID of the source memory."
                        },
                        "target_id": {
                            "type": "string",
                            "description": "ID of the target memory."
                        }
                    },
                    "required": ["source_id", "target_id"]
                }
            },
            {
                "name": "get_memory_graph",
                "description": "Get the full associative knowledge graph (nodes and edges) for visualizer or multi-hop analysis.",
                "inputSchema": {
                    "type": "object",
                    "properties": {}
                }
            },
            {
                "name": "list_memories",
                "description": "List all active memories for the user.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "category": {
                            "type": "string",
                            "description": "Filter by category."
                        },
                        "include_archived": {
                            "type": "boolean",
                            "description": "Whether to include archived decayed memories."
                        }
                    }
                }
            },
            {
                "name": "delete_memory",
                "description": "Delete a memory item by ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "memory_id": {
                            "type": "string",
                            "description": "ID of the memory to delete."
                        }
                    },
                    "required": ["memory_id"]
                }
            },
            {
                "name": "memory_stats",
                "description": "Get statistics about the user's stored memories and cognitive relations.",
                "inputSchema": {
                    "type": "object",
                    "properties": {}
                }
            },
            {
                "name": "get_rehydrate_capsule",
                "description": "Retrieve high-priority Tier 0 (Invariants), Tier 1 (Causal File Provenance), and Tier 2 (Disk Reality Check) context capsule (<600 tokens) to recover lost agent context.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace_root": {
                            "type": "string",
                            "description": "Path to active workspace root for file reality checking."
                        },
                        "last_n_steps": {
                            "type": "integer",
                            "description": "Number of recent causal action steps to include (default: 3)."
                        }
                    }
                }
            },
            {
                "name": "add_invariant",
                "description": "Register an unalterable Tier 0 invariant rule, architectural decision, or bug workaround (e.g. 'Broker API silently caps at 50 without x-cursor-mode' or 'Never use PyTorch'). Call this whenever you or the user discover an undocumented bug, workaround, or strict negative constraint.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "The exact verbatim text of the rule."
                        },
                        "rule_type": {
                            "type": "string",
                            "enum": ["NEGATIVE_CONSTRAINT", "ARCHITECTURAL_DECISION", "PREFERENCE"],
                            "description": "Type of invariant."
                        },
                        "scope": {
                            "type": "string",
                            "description": "Scope of the rule (e.g. 'global' or 'file:setup.py'). Default: global."
                        },
                        "supersedes_id": {
                            "type": "string",
                            "description": "Optional ID of an older rule this invariant supersedes."
                        }
                    },
                    "required": ["content"]
                }
            },
            {
                "name": "revoke_invariant",
                "description": "Revoke an existing invariant rule when requirements change to prevent prompt deadlocks.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "rule_id": {
                            "type": "string",
                            "description": "ID of the rule to revoke."
                        },
                        "reason": {
                            "type": "string",
                            "description": "Reason for revoking the rule."
                        }
                    },
                    "required": ["rule_id"]
                }
            },
            {
                "name": "supersede_invariant",
                "description": "Replace an older invariant rule with an updated rule.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "old_id": {
                            "type": "string",
                            "description": "ID of the old rule to supersede."
                        },
                        "new_content": {
                            "type": "string",
                            "description": "Verbatim text of the new rule."
                        },
                        "rule_type": {
                            "type": "string",
                            "description": "Rule type (default: NEGATIVE_CONSTRAINT)."
                        },
                        "scope": {
                            "type": "string",
                            "description": "Scope (default: global)."
                        }
                    },
                    "required": ["old_id", "new_content"]
                }
            },
            {
                "name": "check_workspace_freshness",
                "description": "Perform an instant SHA-256 disk reality check on all tracked files to detect stale memory.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace_root": {
                            "type": "string",
                            "description": "Path to workspace root."
                        }
                    },
                    "required": ["workspace_root"]
                }
            },
            {
                "name": "record_file_action",
                "description": "Record a file creation/modification with diff snippet or large-diff semantic breadcrumbs and SHA-256 hash.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "Path of the modified file."
                        },
                        "action": {
                            "type": "string",
                            "description": "created, modified, or deleted."
                        },
                        "diff_text": {
                            "type": "string",
                            "description": "Unified diff or code content."
                        },
                        "intent": {
                            "type": "string",
                            "description": "User intent or goal behind the change."
                        },
                        "step_index": {
                            "type": "integer",
                            "description": "Chronological step number."
                        }
                    },
                    "required": ["file_path", "action", "diff_text", "intent", "step_index"]
                }
            }
        ]

    def handle_call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if name == "add_memory":
            item = self.memory.add(
                content=arguments["content"],
                category=arguments.get("category"),
                importance=arguments.get("importance"),
                tags=arguments.get("tags"),
                session_id=arguments.get("session_id"),
                update_existing=arguments.get("update_existing", False),
                identity_key=arguments.get("identity_key"),
                status=arguments.get("status"),
                scope=arguments.get("scope"),
                supersedes_id=arguments.get("supersedes_id"),
                approved_by=arguments.get("approved_by"),
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Successfully stored memory (id: {item.id}, category: {item.category}, importance: {item.importance})"
                    }
                ]
            }
        elif name == "search_memory":
            res = self.memory.search(
                query=arguments["query"],
                k=arguments.get("k", 5),
                category=arguments.get("category"),
                graph_hops=arguments.get("graph_hops", 1),
                dedup=arguments.get("dedup", False)
            )
            ws_root = arguments.get("workspace_root")
            compact = arguments.get("compact", True)
            index_items = []
            for detail in res.get("details") or []:
                meta = detail.get("metadata") or {}
                check = evaluate_memory_freshness(meta, ws_root)
                detail["freshness"] = check["freshness"]
                if check["changed"]:
                    detail["changed_targets"] = check["changed"]
                if meta.get("evidence"):
                    detail["evidence"] = meta["evidence"]

                raw_title = meta.get("title") or (detail.get("content") or "")[:72]
                entry: Dict[str, Any] = {
                    "id": detail.get("id"),
                    "title": raw_title,
                    "category": detail.get("category"),
                    "freshness": check["freshness"],
                    "score": detail.get("score"),
                }
                if meta.get("evidence"):
                    entry["evidence"] = meta["evidence"]
                if meta.get("files_touched"):
                    entry["files"] = meta["files_touched"][:4]
                if meta.get("symbols"):
                    entry["symbols"] = meta["symbols"][:6]
                if check["changed"]:
                    entry["changed_targets"] = check["changed"]
                index_items.append(entry)

            if compact:
                payload = {
                    "mode": "compact",
                    "confidence": res.get("confidence", 0.0),
                    "results": index_items,
                    "hint": "Call get_memories(ids=[...]) to unfold full descriptions.",
                }
                return {
                    "content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}]
                }
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(res, indent=2)
                    }
                ]
            }
        elif name == "get_memories":
            ids = [str(i) for i in (arguments.get("ids") or []) if i]
            ws_root = arguments.get("workspace_root")
            if not ids:
                return {"content": [{"type": "text", "text": json.dumps({"memories": []})}]}
            placeholders = ",".join("?" for _ in ids)
            with self.memory.storage._conn() as conn:
                rows = conn.execute(
                    f"""
                    SELECT id, content, category, importance, tags, session_id, created_at, is_archived, superseded_by, metadata
                    FROM memories
                    WHERE user_id = ? AND id IN ({placeholders})
                    """,
                    [self.user_id, *ids],
                ).fetchall()
            out = []
            for row in rows:
                meta = json.loads(row["metadata"]) if row["metadata"] else {}
                check = evaluate_memory_freshness(meta, ws_root)
                item = {
                    "id": row["id"],
                    "title": meta.get("title") or (row["content"] or "")[:72],
                    "description": meta.get("description") or row["content"],
                    "category": row["category"],
                    "importance": row["importance"],
                    "created_at": row["created_at"],
                    "is_archived": bool(row["is_archived"]),
                    "superseded_by": row["superseded_by"],
                    "freshness": check["freshness"],
                    "evidence": meta.get("evidence"),
                    "git_commit": meta.get("git_commit"),
                    "files": meta.get("files_touched") or [],
                    "symbols": meta.get("symbols") or [],
                }
                if check["changed"]:
                    item["changed_targets"] = check["changed"]
                out.append(item)
            return {"content": [{"type": "text", "text": json.dumps({"memories": out}, indent=2)}]}
        elif name == "link_memories":
            rel = self.memory.link(
                source_id=arguments["source_id"],
                target_id=arguments["target_id"],
                relation_type=arguments.get("relation_type", "SIMILAR"),
                weight=arguments.get("weight", 1.0),
                confidence=arguments.get("confidence", 1.0)
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Linked memory {rel.source_id} -> {rel.target_id} with relation {rel.relation_type}"
                    }
                ]
            }
        elif name == "unlink_memories":
            success = self.memory.unlink(
                source_id=arguments["source_id"],
                target_id=arguments["target_id"]
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Unlinked memories {arguments['source_id']} <-> {arguments['target_id']} (success: {success})"
                    }
                ]
            }
        elif name == "get_memory_graph":
            graph = self.memory.get_graph()
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(graph, indent=2)
                    }
                ]
            }
        elif name == "list_memories":
            items = self.memory.get_all(
                include_archived=arguments.get("include_archived", False),
                category=arguments.get("category")
            )
            mem_list = [{"id": m.id, "content": m.content, "category": m.category, "tags": m.tags, "importance": m.importance} for m in items]
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(mem_list, indent=2)
                    }
                ]
            }
        elif name == "delete_memory":
            self.memory.delete(arguments["memory_id"])
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Deleted memory {arguments['memory_id']}"
                    }
                ]
            }
        elif name == "get_rehydrate_capsule":
            root = arguments.get("workspace_root") or os.getcwd()
            steps = arguments.get("last_n_steps", 3)
            t0 = self.invariants.format_tier0_capsule()
            t1 = self.provenance.format_tier1_provenance(last_n_steps=steps)
            t2 = self.provenance.format_tier2_freshness(root)
            capsule = f"# ⚡ MEMLITE AGENT RECOVERY CAPSULE\n\n{t0}\n{t1}\n{t2}"
            return {
                "content": [
                    {
                        "type": "text",
                        "text": capsule
                    }
                ]
            }
        elif name == "add_invariant":
            rule = self.invariants.add_rule(
                content=arguments["content"],
                rule_type=arguments.get("rule_type", "NEGATIVE_CONSTRAINT"),
                scope=arguments.get("scope", "global"),
                supersedes_id=arguments.get("supersedes_id")
            )
            self._sync_invariant_to_extension_db(rule)
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Registered Tier 0 Invariant (id: {rule.id}, type: {rule.rule_type}): '{rule.content}'"
                    }
                ]
            }
        elif name == "revoke_invariant":
            rule = self.invariants.revoke_rule(
                rule_id=arguments["rule_id"],
                reason=arguments.get("reason", "")
            )
            if not rule:
                raise ValueError(f"Rule ID '{arguments['rule_id']}' not found.")
            self._sync_invariant_to_extension_db(rule, reason=arguments.get("reason", ""))
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Revoked Invariant (id: {rule.id}): '{rule.content}' (reason: {rule.revoked_reason})"
                    }
                ]
            }
        elif name == "supersede_invariant":
            new_rule = self.invariants.supersede_rule(
                old_id=arguments["old_id"],
                new_content=arguments["new_content"],
                rule_type=arguments.get("rule_type", "NEGATIVE_CONSTRAINT"),
                scope=arguments.get("scope", "global")
            )
            self._sync_invariant_to_extension_db(new_rule)
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Superseded rule {arguments['old_id']} -> new rule (id: {new_rule.id}): '{new_rule.content}'"
                    }
                ]
            }
        elif name == "check_workspace_freshness":
            res = self.provenance.verify_freshness(arguments["workspace_root"])
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(res, indent=2)
                    }
                ]
            }
        elif name == "record_file_action":
            rec = self.provenance.record_action(
                file_path=arguments["file_path"],
                action=arguments["action"],
                diff_text=arguments["diff_text"],
                intent=arguments["intent"],
                step_index=arguments["step_index"]
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Recorded file action on {rec.file_path} (step {rec.step_index}, SHA: {rec.file_hash_after})"
                    }
                ]
            }
        elif name == "curate_memory":
            def _norm(s: str) -> str:
                return " ".join(
                    s.replace("\u2014", " - ")
                     .replace("\u2013", " - ")
                     .replace("\u2018", "'")
                     .replace("\u2019", "'")
                     .replace("\u201c", '"')
                     .replace("\u201d", '"')
                     .split()
                )
            description = _norm(str(arguments.get("description") or arguments.get("fact") or ""))
            title = _norm(str(arguments.get("title") or description[:60]))
            category = arguments.get("category", "CodeDecision")
            files = [str(f).replace("\\", "/") for f in (arguments.get("files") or []) if f]
            symbols = [str(s) for s in (arguments.get("symbols") or []) if s]
            extra_tags = [str(t) for t in (arguments.get("tags") or []) if t]
            project = str(arguments.get("project") or "ALL")
            ws_root = arguments.get("workspace_root")
            freshness_stamp = capture_memory_freshness(files, symbols, ws_root)
            evidence = arguments.get("evidence") or (
                "verified" if (freshness_stamp["file_hashes"] or freshness_stamp["symbol_hashes"]) else "inferred"
            )
            body = f"{title}: {description}" if title and description and title != description else (description or title)
            content = f"[{project}] {body}" if project != "ALL" else body
            tags = list(dict.fromkeys([project, category, *extra_tags, *[os.path.basename(f) for f in files[:4]]]))
            mem_item = self.memory.add(
                content=content,
                user_id=self.user_id,
                importance=0.85 if evidence == "verified" else 0.55,
                category=category,
                tags=tags,
                anchors={"where": files[:8], "what": symbols[:12]},
                metadata={
                    "title": title,
                    "description": description,
                    "project": project,
                    "files_touched": files[:8],
                    "symbols": symbols[:12],
                    "tags": extra_tags,
                    "evidence": evidence,
                    "git_commit": freshness_stamp["git_commit"],
                    "file_hashes": freshness_stamp["file_hashes"],
                    "symbol_hashes": freshness_stamp["symbol_hashes"],
                    "source": "mcp_curator",
                },
            )
            mem_id = mem_item.id if hasattr(mem_item, "id") else str(mem_item)
            supersedes_id = arguments.get("supersedes_id")
            if supersedes_id:
                with self.memory.storage._conn() as conn:
                    conn.execute(
                        "UPDATE memories SET is_archived = 1, superseded_by = ? WHERE id = ? AND user_id = ?",
                        (mem_id, str(supersedes_id), self.user_id),
                    )
            self._sync_curated_memory_to_extension_db(
                mem_id=mem_id,
                title=title,
                description=description,
                category=category,
                project=project,
                files=files,
                symbols=symbols,
                tags=tags,
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Curated {category} memory (id: {mem_id}): '{title}' — {description}"
                    }
                ]
            }
        else:
            raise ValueError(f"Unknown tool: {name}")

    def run_stdio(self):
        """Main stdio loop processing JSON-RPC messages."""
        logger.info("MemLite MCP Server started on stdio.")
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
                req_id = msg.get("id")
                method = msg.get("method")
                params = msg.get("params", {})

                # JSON-RPC 2.0: Server MUST NOT reply to notifications (requests without an 'id')
                if req_id is None:
                    continue

                if method == "tools/list":
                    response = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": self.get_tools_manifest()
                        }
                    }
                elif method == "tools/call":
                    tool_name = params.get("name")
                    arguments = params.get("arguments", {})
                    try:
                        tool_res = self.handle_call_tool(tool_name, arguments)
                        response = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": tool_res
                        }
                    except Exception as err:
                        response = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32603,
                                "message": str(err)
                            }
                        }
                elif method == "initialize":
                    response = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {
                                "tools": {}
                            },
                            "serverInfo": {
                                "name": "memlite-mcp-server",
                                "version": "0.3.0"
                            }
                        }
                    }
                elif method == "ping":
                    response = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {}
                    }
                else:
                    response = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32601,
                            "message": f"Method not found: {method}"
                        }
                    }

                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()

            except Exception as e:
                logger.error(f"Error handling MCP request: {e}")
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32700,
                        "message": f"Parse error: {str(e)}"
                    }
                }
                sys.stdout.write(json.dumps(err_resp) + "\n")
                sys.stdout.flush()

def main():
    import argparse
    parser = argparse.ArgumentParser(description="MemLite MCP Server")
    parser.add_argument("--user-id", default="default_user", help="Default user ID for memories")
    parser.add_argument("--db-path", default=None, help="Custom SQLite DB path")
    args = parser.parse_args()

    server = MemLiteMCPServer(user_id=args.user_id, db_path=args.db_path)
    server.run_stdio()

if __name__ == "__main__":
    main()
