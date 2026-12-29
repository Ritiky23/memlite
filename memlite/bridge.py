import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional

from memlite.memory import Memory
from memlite.provenance import evaluate_memory_freshness

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("memlite-bridge")

CATEGORY_MAP = {
    "decision": "CodeDecision",
    "code_change": "BugFix",
    "milestone": "Architecture",
    "discussion": "EpisodicChat",
}

IMPORTANCE_MAP = {
    "CodeDecision": 0.85,
    "Architecture": 0.90,
    "BugFix": 0.75,
    "EpisodicChat": 0.45,
}


def _clean_text(text: str, max_chars: int = 1200) -> str:
    normalized = (
        (text or "")
        .replace("\u2014", " - ")
        .replace("\u2013", " - ")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    cleaned = " ".join(normalized.split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


class MemLiteBridge:
    """
    Lightweight line-delimited JSON-RPC bridge over stdin/stdout for memlite-extension.
    Unifies IDE transcript watching and scoped context retrieval on ~/.memlite/memlite.db
    with hybrid FTS5 + FAISS + CognitiveGraphEngine spreading activation.
    """

    def __init__(self, user_id: str = "default_user", db_path: Optional[str] = None):
        kwargs: Dict[str, Any] = {}
        if db_path:
            kwargs["db_path"] = db_path
        self.user_id = user_id
        self.memory = Memory(user_id=user_id, **kwargs)

    def _step_exists(self, step_key: str) -> bool:
        if not step_key:
            return False
        with self.memory.storage._conn() as conn:
            row = conn.execute(
                "SELECT id FROM memories WHERE user_id = ? AND json_extract(metadata, '$.step_key') = ? LIMIT 1",
                (self.user_id, step_key),
            ).fetchone()
            return row is not None

    def handle_ingest_step(self, params: Dict[str, Any]) -> Dict[str, Any]:
        step_key = str(params.get("stepKey") or "")
        if step_key and self._step_exists(step_key):
            return {"status": "duplicate", "stepKey": step_key}

        question = _clean_text(str(params.get("question") or ""), 300)
        answer = _clean_text(str(params.get("answer") or ""), 900)
        if not question and not answer:
            return {"status": "skipped", "reason": "empty"}

        context_type = str(params.get("contextType") or "discussion")
        if context_type == "discussion" and not params.get("curated"):
            return {"status": "skipped", "reason": "raw_discussion_noise"}

        category = CATEGORY_MAP.get(context_type, "CodeDecision")
        importance = IMPORTANCE_MAP.get(category, 0.5)

        project = str(params.get("project") or "ALL")
        files_touched: List[str] = [
            str(f).replace("\\", "/") for f in (params.get("filesTouched") or []) if f
        ]
        symbols: List[str] = [str(s) for s in (params.get("symbols") or []) if s]
        conversation_id = str(params.get("conversationId") or "")

        content = f"[{project}] {question} — {answer}" if question and answer else (question or answer)
        tags = list(dict.fromkeys([project, context_type, *[os.path.basename(f) for f in files_touched[:4]]]))

        mem_item = self.memory.add(
            content=content,
            user_id=self.user_id,
            importance=importance,
            category=category,
            tags=tags,
            anchors={
                "where": files_touched[:8],
                "what": symbols[:12],
            },
            session_id=conversation_id or None,
            metadata={
                "step_key": step_key,
                "project": project,
                "context_type": context_type,
                "files_touched": files_touched[:8],
                "symbols": symbols[:12],
                "source": "ide_watcher",
            },
        )
        mem_id = mem_item.id if hasattr(mem_item, "id") else str(mem_item)
        return {"status": "indexed", "id": mem_id, "category": category}

    def handle_search_context(self, params: Dict[str, Any]) -> Dict[str, Any]:
        query = str(params.get("query") or "").strip()
        file_paths: List[str] = [
            str(f).replace("\\", "/") for f in (params.get("filePaths") or []) if f
        ]
        k = int(params.get("k") or 5)
        project = params.get("project")

        search_query = query or " ".join(os.path.basename(p) for p in file_paths[:3])
        if not search_query:
            return {"results": []}

        # 1. Hybrid semantic + FTS5 + CognitiveGraph spreading activation
        hits = self.memory.retriever.retrieve(
            query=search_query,
            user_id=self.user_id,
            k=max(k * 2, 8),
            graph_hops=1,
        )

        # 2. Boost items that match active file or 1-hop imported files
        target_basenames = {os.path.basename(p).lower() for p in file_paths if p}
        scored: List[Dict[str, Any]] = []
        seen_ids = set()

        for res in hits:
            if not res.id or res.id in seen_ids:
                continue
            seen_ids.add(res.id)

            meta = res.metadata or {}
            item_files = [str(f).replace("\\", "/").lower() for f in (meta.get("files_touched") or [])]
            item_project = meta.get("project")
            if project and project != "ALL" and item_project and item_project not in ("ALL", project):
                continue

            score = float(res.score)
            # Boost 1-hop file/import relevance and high-value coding categories
            if any(any(tb in f for tb in target_basenames) for f in item_files):
                score += 0.25
            if res.category in ("Invariant", "Architecture", "CodeDecision", "BugFix"):
                score += 0.15
            if meta.get("source") in ("mcp_curator", "ide_curator"):
                score += 0.30

            fresh = evaluate_memory_freshness(meta, params.get("workspaceRoot"))
            scored.append({
                "id": res.id,
                "content": _clean_text(res.content, 240),
                "category": res.category,
                "score": round(score, 4),
                "files": meta.get("files_touched") or [],
                "symbols": meta.get("symbols") or [],
                "freshness": fresh["freshness"],
                "changedTargets": fresh["changed"],
                "evidence": meta.get("evidence"),
            })

        # 3. Also pull direct FTS5/basename matches for 1-hop imported files if not already included
        if target_basenames:
            with self.memory.storage._conn() as conn:
                for base in list(target_basenames)[:5]:
                    rows = conn.execute(
                        """
                        SELECT id, content, category, metadata
                        FROM memories
                        WHERE user_id = ? AND is_archived = 0
                          AND (lower(tags) LIKE ? OR lower(metadata) LIKE ?)
                        ORDER BY importance DESC, created_at DESC
                        LIMIT 4
                        """,
                        (self.user_id, f"%{base}%", f"%{base}%"),
                    ).fetchall()
                    for row in rows:
                        if row["id"] in seen_ids:
                            continue
                        seen_ids.add(row["id"])
                        meta = json.loads(row["metadata"]) if row["metadata"] else {}
                        item_project = meta.get("project")
                        if project and project != "ALL" and item_project and item_project not in ("ALL", project):
                            continue
                        scored.append({
                            "id": row["id"],
                            "content": _clean_text(row["content"], 240),
                            "category": row["category"],
                            "score": 0.65,
                            "files": meta.get("files_touched") or [],
                            "symbols": meta.get("symbols") or [],
                        })

        scored.sort(key=lambda x: x["score"], reverse=True)
        return {"results": scored[:k]}

    def handle_migrate_json(self, params: Dict[str, Any]) -> Dict[str, Any]:
        json_path = str(params.get("jsonPath") or os.path.expanduser("~/.memlite/memlite_db.json"))
        limit = int(params.get("limit") or 150)
        if not os.path.exists(json_path):
            return {"migrated": 0, "reason": "not_found"}

        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        nodes = data.get("nodes") or []
        per_project_limit = int(params.get("perProjectLimit") or 40)
        by_project: Dict[str, List[Dict[str, Any]]] = {}
        for n in reversed(nodes):
            if n.get("contextType") not in ("decision", "code_change", "milestone"):
                continue
            proj = str(n.get("project") or "ALL")
            bucket = by_project.setdefault(proj, [])
            if len(bucket) < per_project_limit:
                bucket.append(n)

        prioritized = [n for bucket in by_project.values() for n in bucket][:limit]

        migrated = 0
        for node in prioritized:
            conv_id = node.get("conversationId") or "legacy"
            step_idx = node.get("stepIndex")
            step_key = f"{conv_id}_{step_idx}" if step_idx is not None else f"legacy_{node.get('id')}"
            res = self.handle_ingest_step({
                "stepKey": step_key,
                "question": node.get("question") or "",
                "answer": node.get("answer") or "",
                "project": node.get("project") or "ALL",
                "contextType": node.get("contextType") or "code_change",
                "filesTouched": node.get("filesTouched") or ([node["fileRef"]] if node.get("fileRef") else []),
                "symbols": node.get("symbols") or [],
                "conversationId": conv_id,
            })
            if res.get("status") == "indexed":
                migrated += 1

        return {"migrated": migrated, "scanned": len(prioritized)}

    def handle_curate_fact(self, params: Dict[str, Any]) -> Dict[str, Any]:
        fact = _clean_text(str(params.get("fact") or ""), 500)
        if not fact:
            return {"status": "skipped", "reason": "empty"}

        step_key = str(params.get("stepKey") or "")
        if step_key and self._step_exists(step_key):
            return {"status": "duplicate", "stepKey": step_key}

        category = str(params.get("category") or "CodeDecision")
        if category not in ("Architecture", "BugFix", "CodeDecision", "Workaround", "Invariant"):
            category = "CodeDecision"

        project = str(params.get("project") or "ALL")
        files_touched: List[str] = [
            str(f).replace("\\", "/") for f in (params.get("files") or []) if f
        ]
        symbols: List[str] = [str(s) for s in (params.get("symbols") or []) if s]
        supersedes_id = params.get("supersedesId")

        content = f"[{project}] {fact}" if project != "ALL" else fact
        tags = list(dict.fromkeys([project, category, *[os.path.basename(f) for f in files_touched[:4]]]))

        mem_item = self.memory.add(
            content=content,
            user_id=self.user_id,
            importance=IMPORTANCE_MAP.get(category, 0.85),
            category=category,
            tags=tags,
            anchors={"where": files_touched[:8], "what": symbols[:12]},
            metadata={
                "step_key": step_key,
                "project": project,
                "files_touched": files_touched[:8],
                "symbols": symbols[:12],
                "source": "ide_curator",
            },
        )
        mem_id = mem_item.id if hasattr(mem_item, "id") else str(mem_item)

        if supersedes_id:
            with self.memory.storage._conn() as conn:
                conn.execute(
                    "UPDATE memories SET is_archived = 1, superseded_by = ? WHERE id = ? AND user_id = ?",
                    (mem_id, str(supersedes_id), self.user_id),
                )

        return {"status": "curated", "id": mem_id, "category": category}

    def handle_purge_noise(self) -> Dict[str, Any]:
        with self.memory.storage._conn() as conn:
            cur = conn.execute(
                "UPDATE memories SET is_archived = 1 WHERE user_id = ? AND category = 'EpisodicChat' AND is_archived = 0",
                (self.user_id,),
            )
            return {"archived": cur.rowcount}

    def handle_consolidate(self) -> Dict[str, Any]:
        archived = self.memory.cleanup(user_id=self.user_id)
        return {"archived": archived}

    def dispatch(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "ping":
            return {"ok": True, "db_path": self.memory.config.db_path}
        if method == "ingest_step":
            return self.handle_ingest_step(params)
        if method == "curate_fact":
            return self.handle_curate_fact(params)
        if method == "purge_noise":
            return self.handle_purge_noise()
        if method == "search_context":
            return self.handle_search_context(params)
        if method == "migrate_json":
            return self.handle_migrate_json(params)
        if method == "consolidate":
            return self.handle_consolidate()
        raise ValueError(f"Unknown bridge method: {method}")

    def run_stdio(self) -> None:
        logger.info("MemLite Bridge started on stdio")
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            req_id = None
            try:
                req = json.loads(line)
                req_id = req.get("id")
                method = req.get("method", "")
                params = req.get("params") or {}
                result = self.dispatch(method, params)
                resp = {"id": req_id, "result": result}
            except Exception as exc:
                logger.error("Bridge error: %s", exc)
                resp = {"id": req_id, "error": str(exc)}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="MemLite IDE JSON-RPC Bridge")
    parser.add_argument("--user-id", default="default_user")
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args()

    bridge = MemLiteBridge(user_id=args.user_id, db_path=args.db_path)
    bridge.run_stdio()


if __name__ == "__main__":
    main()
