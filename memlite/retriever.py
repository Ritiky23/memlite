import json
import numpy as np
from datetime import datetime, timezone
from typing import List, Dict, Tuple, Optional, Any
from memlite.models import MemoryItem, MemorySearchResult, utc_now
from memlite.config import MemLiteConfig
from memlite.graph import CognitiveGraphEngine

try:
    import faiss
except ImportError:
    faiss = None

class MemoryRetriever:
    def __init__(self, storage, embedder, config: MemLiteConfig):
        self.storage = storage
        self.embedder = embedder
        self.config = config
        self.graph_engine = CognitiveGraphEngine(storage)
        # Cache for FAISS indexes: user_id -> (faiss_index, list_of_memory_items)
        self._index_cache: Dict[str, Tuple[Optional[object], List[MemoryItem]]] = {}
        # Cache for vectorized NumPy dot-product search: user_id -> (norm_matrix, mem_ids)
        self._matrix_cache: Dict[str, Tuple[Optional[np.ndarray], List[str]]] = {}
        self._last_data_version: Optional[int] = None
        self._reranker = None

    def _sync_cross_process_cache(self) -> None:
        """Invalidate in-memory caches if another process committed to the SQLite file."""
        if not hasattr(self.storage, "get_data_version"):
            return
        try:
            ver = self.storage.get_data_version()
        except Exception:
            return
        if self._last_data_version is not None and ver != self._last_data_version:
            self._index_cache.clear()
            self._matrix_cache.clear()
            self.graph_engine.invalidate_cache(None)
        self._last_data_version = ver

    _OBSOLETE_STATUSES = frozenset(("superseded", "obsolete", "deprecated", "archived", "revoked"))
    _UNAPPROVED_STATUSES = frozenset(("proposed", "proposal", "draft", "unapproved", "pending"))

    @classmethod
    def _infer_record_status(cls, item: MemoryItem) -> str:
        """Read explicit lifecycle status from metadata or top-level JSON contract fields."""
        meta_status = (item.metadata or {}).get("status")
        if meta_status is not None and str(meta_status).strip():
            return str(meta_status).strip().lower()
        raw = (item.content or "").strip()
        if raw.startswith("{") and raw.endswith("}"):
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                return "active"
            if isinstance(parsed, dict):
                for key in ("status", "state", "lifecycle_status", "approval_status"):
                    val = parsed.get(key)
                    if val is not None and str(val).strip():
                        return str(val).strip().lower()
                # Also honor non-standard lifecycle marker values (e.g. "action": "proposal")
                action_val = str(parsed.get("action") or "").strip().lower()
                if action_val in cls._OBSOLETE_STATUSES or action_val in cls._UNAPPROVED_STATUSES:
                    return action_val
        return "active"

    def _rerank_base_scores(
        self,
        query: str,
        mem_dict: Dict[str, MemoryItem],
        raw_hybrid_scores: Dict[str, float],
        k: int,
    ) -> None:
        """Optional two-stage local cross-encoder reranking of raw text relevance.

        Runs BEFORE cognitive graph activation and lifecycle status demotion so
        generic relevance scoring never overwrites CAUSAL / SUPERSEDES contracts.
        Uses a smooth sigmoid instead of min-max scaling to avoid crushing terse
        structured records to 0.0.
        """
        pool_size = min(len(raw_hybrid_scores), max(k * 3, 10))
        if pool_size < 2:
            return
        try:
            if self._reranker is None:
                from fastembed.rerank.cross_encoder import TextCrossEncoder
                self._reranker = TextCrossEncoder(model_name=self.config.reranker_model)
            top_ids = [
                m_id for m_id, _ in sorted(
                    raw_hybrid_scores.items(), key=lambda x: x[1], reverse=True
                )[:pool_size]
            ]
            docs = [mem_dict[m_id].content for m_id in top_ids]
            ce_scores = list(self._reranker.rerank(query, docs))
            if not ce_scores:
                return
            for m_id, raw_ce in zip(top_ids, ce_scores):
                x = max(-20.0, min(20.0, float(raw_ce)))
                sig_ce = 1.0 / (1.0 + float(np.exp(-x)))
                raw_hybrid_scores[m_id] = 0.70 * raw_hybrid_scores[m_id] + 0.30 * sig_ce
        except Exception:
            return

    def invalidate_cache(self, user_id: str):
        """Invalidate the cached FAISS index, NumPy matrix, and cognitive graph for a user."""
        self._index_cache.pop(user_id, None)
        self._matrix_cache.pop(user_id, None)
        self.graph_engine.invalidate_cache(user_id)

    def _build_norm_matrix(self, valid_memories: List[MemoryItem]) -> Tuple[Optional[np.ndarray], List[str]]:
        """Build an L2-normalized float32 matrix when all embeddings share the same dimension."""
        if not valid_memories:
            return None, []
        first_dim = len(valid_memories[0].embedding)
        if first_dim == 0 or any(len(m.embedding) != first_dim for m in valid_memories):
            return None, []
        mat = np.array([m.embedding for m in valid_memories], dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return mat / norms, [m.id for m in valid_memories]

    def _get_or_create_index(self, user_id: str) -> Tuple[Optional[object], List[MemoryItem]]:
        """Retrieve the index for a user, or build one from scratch if not cached."""
        if user_id in self._index_cache:
            return self._index_cache[user_id]
            
        memories = self.storage.get_all_memories(user_id=user_id, include_archived=False)
        valid_memories = [m for m in memories if m.embedding is not None]
        
        if not valid_memories:
            self._matrix_cache[user_id] = (None, [])
            return None, []

        norm_mat, mem_ids = self._build_norm_matrix(valid_memories)
        self._matrix_cache[user_id] = (norm_mat, mem_ids)
            
        if faiss is None or norm_mat is None:
            self._index_cache[user_id] = (None, valid_memories)
            return None, valid_memories
        
        d = norm_mat.shape[1]
        index = faiss.IndexFlatIP(d)
        index.add(norm_mat)
        
        self._index_cache[user_id] = (index, valid_memories)
        return index, valid_memories

    def _cosine_similarity(self, vec_a: List[float], vec_b: List[float]) -> float:
        """Compute cosine similarity between two embedding vectors."""
        a = np.array(vec_a, dtype=np.float32)
        b = np.array(vec_b, dtype=np.float32)
        norm_a = np.linalg.norm(a)
        norm_b = np.linalg.norm(b)
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return float(np.dot(a, b) / (norm_a * norm_b))

    def retrieve(
        self,
        user_id: str,
        query: str,
        k: int = 5,
        category: Optional[str | List[str]] = None,
        tags: Optional[List[str]] = None,
        metadata_filters: Optional[Dict[str, Any]] = None,
        dedup: bool = False,
        dedup_threshold: float = 0.88,
        graph_hops: int = 1,
        graph_weight: float = 0.15,
        reinforce_hebbian: bool = True
    ) -> List[MemorySearchResult]:
        """
        Retrieve memories for a user matching a query, ranked by hybrid score
        plus spreading activation across the cognitive knowledge graph.
        """
        # 0. Multi-process safety: detect external writes via SQLite PRAGMA data_version
        self._sync_cross_process_cache()

        # 1. Fetch memories from vector index and DB
        index, all_memories = self._get_or_create_index(user_id)
        
        candidate_memories = all_memories
        if category is not None:
            cat_list = [category] if isinstance(category, str) else category
            candidate_memories = [m for m in candidate_memories if m.category in cat_list]
        if tags:
            tag_set = set(t.lower() for t in tags)
            candidate_memories = [m for m in candidate_memories if any(t.lower() in tag_set for t in m.tags)]
        if metadata_filters:
            candidate_memories = [
                m for m in candidate_memories
                if all(m.metadata.get(kf) == vf for kf, vf in metadata_filters.items())
            ]

        if not candidate_memories:
            db_mems = self.storage.get_all_memories(
                user_id=user_id,
                include_archived=False,
                category=category,
                tags=tags,
                metadata_filters=metadata_filters
            )
            candidate_memories = db_mems

        if not candidate_memories:
            return []

        # 2. Vector Similarity Search
        vector_sim_map: Dict[str, float] = {}
        try:
            query_emb = self.embedder.embed_text(query)
            query_vector = np.array(query_emb, dtype=np.float32)
            norm = np.linalg.norm(query_vector)
            if norm > 0:
                query_vector = query_vector / norm

            norm_mat, mat_ids = self._matrix_cache.get(user_id, (None, []))
            if index is not None and faiss is not None and len(candidate_memories) == len(all_memories):
                query_2d = np.expand_dims(query_vector, axis=0)
                distances, indices = index.search(query_2d, len(all_memories))
                for dist, idx in zip(distances[0], indices[0]):
                    if idx != -1 and idx < len(all_memories):
                        vector_sim_map[all_memories[idx].id] = float(dist)
            elif norm_mat is not None and norm_mat.shape[1] == query_vector.shape[0] and norm > 0:
                # Vectorized BLAS dot product — exact cosine similarity across all
                # cached records in ~0.2ms even for thousands of memories (no FAISS needed).
                sims = norm_mat @ query_vector
                cand_ids = {m.id for m in candidate_memories}
                if len(cand_ids) == len(mat_ids):
                    vector_sim_map = {mid: float(s) for mid, s in zip(mat_ids, sims)}
                else:
                    for mid, s in zip(mat_ids, sims):
                        if mid in cand_ids:
                            vector_sim_map[mid] = float(s)
                    for m in candidate_memories:
                        if m.id not in vector_sim_map:
                            vector_sim_map[m.id] = 0.0
            else:
                for m in candidate_memories:
                    if m.embedding is not None:
                        sim = self._cosine_similarity(m.embedding, query_emb)
                        vector_sim_map[m.id] = sim
                    else:
                        vector_sim_map[m.id] = 0.0
        except Exception:
            for m in candidate_memories:
                vector_sim_map[m.id] = 0.0

        # 3. FTS5 BM25 Keyword Search
        keyword_score_map: Dict[str, float] = {}
        if self.config.hybrid_search:
            fts_results = self.storage.search_keyword(
                query=query,
                user_id=user_id,
                k=max(k * 4, 30),
                category=category
            )
            for fts_item, kw_score in fts_results:
                keyword_score_map[fts_item.id] = kw_score

        # 4. Direct Hybrid Score Calculation
        now = utc_now()
        mem_dict = {m.id: m for m in candidate_memories}

        w_sim = self.config.similarity_weight
        w_kw = self.config.keyword_weight if self.config.hybrid_search else 0.0
        w_imp = self.config.importance_weight
        w_rec = self.config.recency_weight
        total_weight = w_sim + w_kw + w_imp + w_rec or 1.0

        # Smooth absolute cosine mapping preserves relative proximity for terse
        # companion records (e.g. approval records) without amplifying small
        # look-alike noise gaps across a narrow pool.
        raw_hybrid_scores: Dict[str, float] = {}
        for item in candidate_memories:
            vec_sim = vector_sim_map.get(item.id, 0.0)
            kw_score = keyword_score_map.get(item.id, 0.0)

            decay_rate = self.config.get_decay_rate(item.category)
            time_diff = (now - item.last_accessed).total_seconds() / 86400.0
            recency = float(np.exp(-decay_rate * max(0.0, time_diff)))
            importance = item.importance
            norm_vec_sim = float(np.clip((vec_sim + 1.0) / 2.0, 0.0, 1.0))

            hybrid_score = (
                w_sim * norm_vec_sim
                + w_kw * kw_score
                + w_imp * importance
                + w_rec * recency
            ) / total_weight
            raw_hybrid_scores[item.id] = hybrid_score

        # 4b. Optional cross-encoder reranking on raw text relevance ONLY
        #     (runs before graph spreading activation & status/SUPERSEDES rules)
        if self.config.reranker_enabled and len(raw_hybrid_scores) > 1:
            self._rerank_base_scores(query, mem_dict, raw_hybrid_scores, k=k)

        # 5. Cognitive Spreading Activation (Graph Multi-Hop Reasoning)
        graph_activations: Dict[str, Tuple[float, int, str]] = {}
        superseded_targets: set = set()
        # Identify records explicitly targeted by a SUPERSEDES relation so obsolete
        # records don't outrank their active replacements during active search.
        all_rels = self.graph_engine.get_relations_cached(user_id)
        for rel in all_rels:
            rel_name = rel.relation_type.value if hasattr(rel.relation_type, "value") else str(rel.relation_type)
            if rel_name == "SUPERSEDES":
                src_item = mem_dict.get(rel.source_id) or self.storage.get_memory(rel.source_id)
                dst_item = mem_dict.get(rel.target_id) or self.storage.get_memory(rel.target_id)
                if src_item and dst_item and not self.graph_engine.can_supersede(src_item, dst_item):
                    continue
                if src_item and not dst_item and self.graph_engine.is_unapproved(src_item):
                    continue
                superseded_targets.add(rel.target_id)

        if graph_hops > 0:
            # Rank-weighted seeding focuses diffusion on the top 3 confident hits
            # so weak #4-#5 look-alikes don't amplify their own distractors.
            rank_multipliers = (1.0, 0.55, 0.30)
            sorted_seeds = sorted(raw_hybrid_scores.items(), key=lambda x: x[1], reverse=True)
            top_seeds = {
                m_id: score * rank_multipliers[idx]
                for idx, (m_id, score) in enumerate(sorted_seeds[:3])
                if score > 0.15
            }
            
            if top_seeds:
                graph_activations = self.graph_engine.spreading_activation(
                    user_id=user_id,
                    seed_scores=top_seeds,
                    max_hops=max(graph_hops, 2) if superseded_targets else graph_hops,
                    decay=0.75
                )

        # 6. Fuse Hybrid Scores + Cognitive Graph Activation
        results: List[MemorySearchResult] = []
        all_ids_to_consider = set(candidate_memories_map := {m.id: m for m in candidate_memories})
        # If graph activation found nodes outside current candidate list, load them
        for act_id in graph_activations:
            if act_id not in all_ids_to_consider:
                activated_mem = self.storage.get_memory(act_id)
                if activated_mem and not activated_mem.is_archived:
                    if category is not None:
                        cat_list = [category] if isinstance(category, str) else category
                        if activated_mem.category not in cat_list:
                            continue
                    if tags:
                        tag_set = set(t.lower() for t in tags)
                        if not any(t.lower() in tag_set for t in activated_mem.tags):
                            continue
                    if metadata_filters:
                        if not all(activated_mem.metadata.get(kf) == vf for kf, vf in metadata_filters.items()):
                            continue
                    all_ids_to_consider.add(act_id)
                    mem_dict[act_id] = activated_mem

        for item_id in all_ids_to_consider:
            item = mem_dict.get(item_id)
            if not item:
                continue

            base_score = raw_hybrid_scores.get(item_id, 0.0)
            act_energy, hop_dist, via_rel = graph_activations.get(item_id, (0.0, 0, None))

            # Blend incoming graph activation for all nodes (including seeds) so
            # strong seed nodes aren't leapfrogged by weaker non-seed neighbors.
            final_score = base_score + (graph_weight * act_energy if act_energy > 0 else 0.0)

            # First-class lifecycle status & SUPERSEDES edge demotion on active search
            status = self._infer_record_status(item)
            if item_id in superseded_targets or status in self._OBSOLETE_STATUSES:
                final_score *= 0.55
            elif status in self._UNAPPROVED_STATUSES:
                final_score *= 0.80
            vec_sim = vector_sim_map.get(item_id, 0.0)
            kw_score = keyword_score_map.get(item_id, 0.0)
            importance = item.importance

            decay_rate = self.config.get_decay_rate(item.category)
            time_diff = (now - item.last_accessed).total_seconds() / 86400.0
            recency = float(np.exp(-decay_rate * max(0.0, time_diff)))

            item_meta = item.metadata or {}
            results.append(MemorySearchResult(
                id=item.id,
                content=item.content,
                similarity=float(round(vec_sim, 4)),
                keyword_score=float(round(kw_score, 4)),
                graph_score=float(round(act_energy, 4)),
                hop_distance=hop_dist,
                via_relation=via_rel if hop_dist > 0 else None,
                importance=float(round(importance, 4)),
                recency=float(round(recency, 4)),
                score=float(round(final_score, 4)),
                category=item.category,
                tags=item.tags,
                anchors=item.anchors,
                metadata=item_meta,
                status=status,
                approved_by=(str(item_meta["approved_by"]) if item_meta.get("approved_by") else None),
                revision=self.graph_engine._extract_record_revision(item),
                scope=(str(item_meta["scope"]) if item_meta.get("scope") else None),
                superseded_by=item.superseded_by,
                content_sha256=self.graph_engine._extract_explicit_content_hash(item),
            ))

        results.sort(key=lambda x: x.score, reverse=True)

        # Superseded-replacement resolution:
        # When the query's strongest raw match is itself a SUPERSEDED record
        # (including when metadata_filters/tags hid that superseded record from
        # candidate_memories), follow outgoing/incoming explicit replacement links
        # transitively across chains (A <- B <- C <- D, cycle-safe) to promote its
        # active successor to #1 within `results` — never returning filtered-out items.
        if graph_hops > 0 and raw_hybrid_scores and superseded_targets:
            all_mem_dict = {m.id: m for m in all_memories}
            all_mem_dict.update(mem_dict)
            best_raw_id = max(raw_hybrid_scores, key=raw_hybrid_scores.get)
            best_raw_score = raw_hybrid_scores[best_raw_id]

            # If filters hid any superseded record, check whether a hidden
            # superseded record actually had a stronger raw match than best_raw_id.
            if metadata_filters or tags:
                q_emb_local = locals().get("query_emb")
                for sup_id in superseded_targets:
                    if sup_id in raw_hybrid_scores:
                        continue
                    sup_item = all_mem_dict.get(sup_id)
                    if not sup_item or sup_item.embedding is None or q_emb_local is None:
                        continue
                    if category is not None:
                        cat_list = [category] if isinstance(category, str) else category
                        if sup_item.category not in cat_list:
                            continue
                    sup_vec = self._cosine_similarity(sup_item.embedding, q_emb_local)
                    sup_norm = float(np.clip((sup_vec + 1.0) / 2.0, 0.0, 1.0))
                    sup_kw = keyword_score_map.get(sup_id, 0.0)
                    sup_score = (w_sim * sup_norm + w_kw * sup_kw + w_imp * sup_item.importance + w_rec) / total_weight
                    if sup_score > best_raw_score:
                        best_raw_score = sup_score
                        best_raw_id = sup_id

            if best_raw_id in superseded_targets:
                active_successors: set = set()
                visited: set = {best_raw_id}
                frontier: List[str] = [best_raw_id]
                depth = 0
                while frontier and depth < 10:
                    depth += 1
                    next_frontier: List[str] = []
                    for cur_id in frontier:
                        for rel in all_rels:
                            rel_name = rel.relation_type.value if hasattr(rel.relation_type, "value") else str(rel.relation_type)
                            if rel_name != "SUPERSEDES" or rel.target_id != cur_id:
                                continue
                            src_id = rel.source_id
                            src_item = all_mem_dict.get(src_id)
                            cur_item = all_mem_dict.get(cur_id)
                            if not src_item or (cur_item and not self.graph_engine.can_supersede(src_item, cur_item)):
                                continue
                            if not cur_item and self.graph_engine.is_unapproved(src_item):
                                continue
                            src_status = self._infer_record_status(src_item)
                            if src_id not in superseded_targets and src_status not in self._OBSOLETE_STATUSES:
                                active_successors.add(src_id)
                            elif src_id not in visited:
                                visited.add(src_id)
                                next_frontier.append(src_id)

                            # Also inspect bridge records (e.g. approvals) whose explicit
                            # CAUSAL edge points at the active replacement.
                            for b_rel in all_rels:
                                b_name = b_rel.relation_type.value if hasattr(b_rel.relation_type, "value") else str(b_rel.relation_type)
                                if b_name != "CAUSAL" or not (b_rel.metadata or {}).get("explicit_ref"):
                                    continue
                                if (b_rel.metadata or {}).get("ref_kind") == "proposed_supersedes":
                                    continue
                                other_id = b_rel.target_id if b_rel.source_id == src_id else b_rel.source_id if b_rel.target_id == src_id else None
                                if not other_id or other_id == cur_id or other_id in visited:
                                    continue
                                other_item = all_mem_dict.get(other_id)
                                if not other_item:
                                    continue
                                other_status = self._infer_record_status(other_item)
                                if other_status in self._OBSOLETE_STATUSES or other_status in self._UNAPPROVED_STATUSES:
                                    continue
                                if other_id not in superseded_targets:
                                    active_successors.add(other_id)
                                else:
                                    visited.add(other_id)
                                    next_frontier.append(other_id)
                    frontier = next_frontier

                if active_successors:
                    # Prefer the highest-scoring active successor already inside `results`
                    succ_idx = next((i for i, r in enumerate(results) if r.id in active_successors), None)
                    if succ_idx is not None and succ_idx > 0:
                        succ_item = results.pop(succ_idx)
                        results.insert(0, succ_item)

        # Explicit-citation companion retrieval:
        # When #1 is directly connected via a CAUSAL edge carrying an explicit_ref
        # (e.g. ADR <-> approval record, bug <-> fix PR, contract <-> auth rule),
        # promote its best non-superseded companion right behind #1 so paired
        # evidence travels together instead of being split by unlinked look-alikes.
        if graph_hops > 0 and len(results) >= 2 and results[0].id:
            top1_id = results[0].id
            companion_ids: set = set()
            for rel in all_rels:
                rel_name = rel.relation_type.value if hasattr(rel.relation_type, "value") else str(rel.relation_type)
                if rel_name != "CAUSAL":
                    continue
                rel_meta = rel.metadata or {}
                if not rel_meta.get("explicit_ref"):
                    continue
                # Never let a blocked/unapproved replacement claim hijack the #2
                # companion slot away from #1's real approval/supporting record.
                if rel_meta.get("ref_kind") == "proposed_supersedes":
                    continue
                if rel.source_id == top1_id and rel.target_id not in superseded_targets:
                    companion_ids.add(rel.target_id)
                elif rel.target_id == top1_id and rel.source_id not in superseded_targets:
                    companion_ids.add(rel.source_id)
            if companion_ids:
                best_idx = next(
                    (i for i in range(1, len(results)) if results[i].id in companion_ids),
                    None,
                )
                if best_idx is not None and best_idx > 1:
                    companion_item = results.pop(best_idx)
                    results.insert(1, companion_item)

        # 7. Deduplication (MMR)
        if dedup:
            deduped_results: List[MemorySearchResult] = []
            for candidate in results:
                cand_item = mem_dict.get(candidate.id)
                cand_emb = cand_item.embedding if cand_item else None
                is_duplicate = False
                if cand_emb is not None:
                    for accepted in deduped_results:
                        acc_item = mem_dict.get(accepted.id)
                        if acc_item and acc_item.embedding is not None:
                            sim_between = self._cosine_similarity(cand_emb, acc_item.embedding)
                            if sim_between >= dedup_threshold:
                                is_duplicate = True
                                break
                if not is_duplicate:
                    deduped_results.append(candidate)
            results = deduped_results

        top_results = results[:k]

        # 8. Update access timestamps in a single batched transaction
        accessed_ids = [res.id for res in top_results if res.id]
        if accessed_ids:
            self.storage.update_last_accessed_batch(accessed_ids, timestamp=now)
            for aid in accessed_ids:
                orig_item = mem_dict.get(aid)
                if orig_item:
                    orig_item.last_accessed = now

        # 9. Hebbian Co-Recall Reinforcement
        if reinforce_hebbian and len(top_results) >= 2:
            recalled_ids = [r.id for r in top_results if r.id is not None]
            self.storage.reinforce_co_recall(user_id=user_id, memory_ids=recalled_ids)
            self.graph_engine.invalidate_cache(user_id)

        return top_results
