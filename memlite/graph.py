import json
import re
import uuid
from typing import List, Dict, Tuple, Optional, Any, Set
from datetime import datetime
from memlite.models import (
    MemoryItem,
    MemoryRelation,
    RelationType,
    UniversalAnchors,
    utc_now
)

try:
    import networkx as nx
except ImportError:
    nx = None

class CognitiveGraphEngine:
    """
    Cognitive Associative Knowledge Graph Engine.
    Handles semantic k-NN auto-linking, universal anchor linking,
    and in-memory spreading activation for multi-hop associative retrieval.
    """

    def __init__(self, storage):
        self.storage = storage
        self._relations_cache: Dict[str, List[MemoryRelation]] = {}
        self._adj_cache: Dict[str, Dict[str, List[Tuple[str, float, float, str, bool]]]] = {}
        self._graph_cache: Dict[str, Any] = {}

    def invalidate_cache(self, user_id: Optional[str] = None) -> None:
        """Invalidate cached relations, adjacency lists, and NetworkX graph."""
        if user_id is None:
            self._relations_cache.clear()
            self._adj_cache.clear()
            self._graph_cache.clear()
        else:
            self._relations_cache.pop(user_id, None)
            self._adj_cache.pop(user_id, None)
            self._graph_cache.pop(user_id, None)

    def get_relations_cached(self, user_id: str) -> List[MemoryRelation]:
        """Return cached relations for a user (invalidated on writes)."""
        cached = self._relations_cache.get(user_id)
        if cached is None:
            cached = self.storage.get_relations(user_id=user_id)
            self._relations_cache[user_id] = cached
        return cached

    def _get_adj_cached(self, user_id: str) -> Dict[str, List[Tuple[str, float, float, str, bool]]]:
        """Return cached directed+reverse adjacency list for spreading activation."""
        adj = self._adj_cache.get(user_id)
        if adj is None:
            adj = {}
            for r in self.get_relations_cached(user_id):
                rel_str = r.relation_type.value if hasattr(r.relation_type, "value") else str(r.relation_type)
                adj.setdefault(r.source_id, []).append((r.target_id, r.weight, r.confidence, rel_str, False))
                adj.setdefault(r.target_id, []).append((r.source_id, r.weight * 0.9, r.confidence, rel_str, True))
            self._adj_cache[user_id] = adj
        return adj

    _REF_IDENTITY_KEYS = ("source_id", "record_id", "decision_id", "doc_id", "adr_id", "id", "slug")
    _SUPERSEDES_REF_KEYS = frozenset(("supersedes", "replaces", "replaced", "deprecated", "obsoletes", "retires", "superseded"))
    _OBSOLETE_STATUSES = frozenset(("superseded", "obsolete", "deprecated", "archived", "revoked"))
    _UNAPPROVED_STATUSES = frozenset(("proposed", "proposal", "draft", "unapproved", "pending"))
    _APPROVED_STATUSES = frozenset(("approved",))
    # Match structured identifiers in Markdown/plain text:
    # - Bracketed tags like [REC:DB-COMPAT-GATE] or [ADR-208]
    # - Standard ticket/doc codes like ADR-208, SEC-441, ADR-AUTH-104, ORG-TEAM-ADR-PAY-304
    _BRACKET_TAG_RE = re.compile(r"\[([A-Za-z][A-Za-z0-9_]*:[A-Za-z0-9_\-\/]{3,}|[A-Z]{2,}-\d{2,})\]")
    _DOC_CODE_RE = re.compile(r"\b([A-Z]{2,8}(?:-[A-Z]{2,8})*-\d{2,6})\b")

    @classmethod
    def infer_record_status(cls, item: MemoryItem) -> str:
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
                action_val = str(parsed.get("action") or "").strip().lower()
                if action_val in cls._OBSOLETE_STATUSES or action_val in cls._UNAPPROVED_STATUSES:
                    return action_val
        return "active"

    @classmethod
    def is_unapproved(cls, item: MemoryItem) -> bool:
        """Return True when a record explicitly marks itself as unapproved/proposed/draft."""
        return cls.infer_record_status(item) in cls._UNAPPROVED_STATUSES

    @classmethod
    def is_approved(cls, item: MemoryItem) -> bool:
        """Return True when a record is explicitly marked as approved."""
        return cls.infer_record_status(item) in cls._APPROVED_STATUSES

    @classmethod
    def can_supersede(cls, source_item: MemoryItem, target_item: MemoryItem) -> bool:
        """Return True if `source_item` has authority to supersede/archive `target_item`.

        Safe-by-default allowlist:
        1. If `target_item` is explicitly marked 'approved', ONLY another record
           explicitly marked 'approved' may supersede, archive, or demote it.
           Missing, unknown, 'rejected', 'in review', 'withdrawn', 'on hold',
           'proposed', 'draft', etc. are all blocked automatically.
        2. Otherwise, an explicitly unapproved source must not supersede/demote
           a non-unapproved target.
        """
        if cls.is_approved(target_item):
            return cls.is_approved(source_item)
        if cls.is_unapproved(source_item) and not cls.is_unapproved(target_item):
            return False
        return True

    @staticmethod
    def _contains_ref_token(text: str, ref: str) -> bool:
        """Exact token-boundary match so 'adr-1' never falsely matches 'adr-10'."""
        if not text or not ref:
            return False
        pattern = rf"(?<![A-Za-z0-9_/\-]){re.escape(ref)}(?![A-Za-z0-9_/\-])"
        return re.search(pattern, text) is not None

    @classmethod
    def _ref_appears_under_supersedes(cls, node: Any, ref: str, in_supersedes: bool = False) -> bool:
        """Return True if ref appears anywhere inside a supersedes/replaces JSON branch."""
        if isinstance(node, str):
            return in_supersedes and cls._contains_ref_token(node, ref)
        if isinstance(node, list):
            return any(cls._ref_appears_under_supersedes(el, ref, in_supersedes) for el in node)
        if isinstance(node, dict):
            for k, v in node.items():
                next_flag = in_supersedes or (str(k).strip().lower() in cls._SUPERSEDES_REF_KEYS)
                if cls._ref_appears_under_supersedes(v, ref, next_flag):
                    return True
        return False

    @classmethod
    def _classify_id_reference(cls, citing_text: str, ref: str) -> RelationType:
        """Classify a verbatim ID citation as SUPERSEDES vs active CAUSAL reference."""
        raw = (citing_text or "").strip()
        if raw.startswith("{") and raw.endswith("}"):
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                if cls._ref_appears_under_supersedes(parsed, ref):
                    return RelationType.SUPERSEDES
        return RelationType.CAUSAL

    @classmethod
    def _extract_record_revision(cls, item: MemoryItem) -> Optional[str]:
        """Extract optional revision identifier from metadata or top-level JSON."""
        meta_rev = (item.metadata or {}).get("revision")
        if meta_rev is not None and str(meta_rev).strip():
            return str(meta_rev).strip()
        raw = (item.content or "").strip()
        if raw.startswith("{") and raw.endswith("}"):
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                return None
            if isinstance(parsed, dict):
                val = parsed.get("revision")
                if val is not None and str(val).strip():
                    return str(val).strip()
        return None

    @classmethod
    def _extract_explicit_content_hash(cls, item: MemoryItem) -> Optional[str]:
        """Return explicit content_sha256 declared on metadata or top-level JSON, else None."""
        meta_hash = (item.metadata or {}).get("content_sha256")
        if meta_hash is not None and str(meta_hash).strip():
            return str(meta_hash).strip().lower()
        raw = (item.content or "").strip()
        if raw.startswith("{") and raw.endswith("}"):
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                return None
            if isinstance(parsed, dict):
                explicit_hash = parsed.get("content_sha256")
                if explicit_hash is not None and str(explicit_hash).strip():
                    return str(explicit_hash).strip().lower()
        return None

    @classmethod
    def _collect_structured_ref_occurrences(
        cls,
        citing_text: str,
        ref: str,
        identity_keys: Optional[List[str]] = None,
    ) -> List[Tuple[bool, Optional[str], Optional[str]]]:
        """Collect all structured JSON occurrences referencing `ref`.

        Returns a list of (in_supersedes, revision, content_sha256) tuples so
        a single JSON record can both approve `doc/x` r2 (CAUSAL) and supersede
        `doc/x` r1 (SUPERSEDES) without conflating the two revisions.
        """
        raw = (citing_text or "").strip()
        if not (raw.startswith("{") and raw.endswith("}")):
            return []
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return []

        keys = set(cls._REF_IDENTITY_KEYS)
        if identity_keys:
            keys.update(k for k in identity_keys if k)

        occurrences: List[Tuple[bool, Optional[str], Optional[str]]] = []

        def _walk(node: Any, in_supersedes: bool = False) -> None:
            if isinstance(node, list):
                for el in node:
                    _walk(el, in_supersedes)
                return
            if isinstance(node, dict):
                has_matching_ref = any(
                    isinstance(node.get(k), str) and node.get(k).strip() == ref
                    for k in keys
                )
                if has_matching_ref:
                    req_rev = node.get("revision")
                    req_hash = node.get("content_sha256")
                    rev_s = str(req_rev).strip() if req_rev is not None and str(req_rev).strip() else None
                    hash_s = str(req_hash).strip().lower() if req_hash is not None and str(req_hash).strip() else None
                    occurrences.append((in_supersedes, rev_s, hash_s))
                for k, v in node.items():
                    next_flag = in_supersedes or (str(k).strip().lower() in cls._SUPERSEDES_REF_KEYS)
                    _walk(v, next_flag)
            elif isinstance(node, str) and in_supersedes and cls._contains_ref_token(node, ref):
                occurrences.append((True, None, None))

        _walk(parsed, False)
        return occurrences

    @classmethod
    def _resolve_structured_ref_relation(
        cls,
        citing_item: MemoryItem,
        target_item: MemoryItem,
        ref: str,
        identity_keys: Optional[List[str]] = None,
    ) -> Tuple[bool, Optional[RelationType]]:
        """Evaluate structured JSON reference occurrences against `target_item`.

        Returns (should_link, relation_type_override).
        - If no structured occurrences exist, returns (True, None) so callers
          fall back to standard text/JSON classification.
        - If structured occurrences exist with revision/hash constraints, only
          matches satisfying all declared constraints are eligible; an active
          (non-supersedes) match wins over a supersedes match.
        """
        occurrences = cls._collect_structured_ref_occurrences(
            citing_item.content or "", ref, identity_keys=identity_keys
        )
        if not occurrences:
            return True, None

        target_rev = cls._extract_record_revision(target_item)
        target_hash = cls._extract_explicit_content_hash(target_item)

        matched_active = False
        matched_supersede = False
        for in_sup, req_rev, req_hash in occurrences:
            if req_rev is not None and target_rev != req_rev:
                continue
            if req_hash is not None and target_hash is not None and target_hash != req_hash:
                continue
            if in_sup:
                matched_supersede = True
            else:
                matched_active = True

        if not matched_active and not matched_supersede:
            return False, None
        if matched_active:
            return True, RelationType.CAUSAL
        return True, RelationType.SUPERSEDES

    @classmethod
    def _extract_identifier_values(
        cls,
        item: MemoryItem,
        identity_keys: Optional[List[str]] = None
    ) -> List[str]:
        """Extract specific identifier strings (e.g. 'org/adr/0019', 'RFC-042') for cross-reference linking."""
        values: List[str] = []
        keys: List[str] = []
        if identity_keys:
            for k in identity_keys:
                if k and k not in keys:
                    keys.append(k)
        for k in cls._REF_IDENTITY_KEYS:
            if k not in keys:
                keys.append(k)

        def _maybe_add(val) -> None:
            if val is None:
                return
            s = str(val).strip()
            if len(s) < 5:
                return
            # Require structural punctuation or digits so plain prose words don't false-link
            if any(ch in s for ch in "/-_") or any(ch.isdigit() for ch in s):
                values.append(s)

        meta = item.metadata or {}
        for k in keys:
            _maybe_add(meta.get(k))

        text = (item.content or "").strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                for k in keys:
                    _maybe_add(parsed.get(k))
        else:
            # Extract structural IDs from Markdown/plain-text headers and doc codes
            first_line = text.splitlines()[0] if text else ""
            for m in cls._BRACKET_TAG_RE.finditer(first_line):
                _maybe_add(m.group(1))
            for m in cls._DOC_CODE_RE.finditer(first_line):
                _maybe_add(m.group(1))

        return list(dict.fromkeys(values))

    def auto_link_new_memory(
        self,
        new_item: MemoryItem,
        existing_memories: List[MemoryItem],
        sim_calc_fn=None,
        similarity_threshold: float = 0.78,
        identity_keys: Optional[List[str]] = None
    ) -> List[MemoryRelation]:
        """
        Automatically forge cognitive edges between a new memory and existing memories:
        1. SIMILAR: High cosine similarity (k-NN).
        2. ENTITY: Shared universal anchors (Who, Where, When, What).
        3. TEMPORAL / PRECEDES: Same session or chronological flow.
        4. SUPERSEDES: Contradiction / update resolution.
        """
        new_relations: List[MemoryRelation] = []
        if not existing_memories:
            return new_relations

        now = utc_now()
        existing_active = [m for m in existing_memories if m.id != new_item.id and not m.is_archived]

        # 1. Semantic Proximity Linking (SIMILAR)
        if new_item.embedding is not None and sim_calc_fn is not None:
            similar_candidates = []
            for target in existing_active:
                if target.embedding is not None:
                    sim = sim_calc_fn(new_item.embedding, target.embedding)
                    if sim >= similarity_threshold:
                        similar_candidates.append((target, sim))
            
            # Sort by similarity and link top matches (up to 3)
            similar_candidates.sort(key=lambda x: x[1], reverse=True)
            for target, sim in similar_candidates[:3]:
                rel = MemoryRelation(
                    id=str(uuid.uuid4()),
                    user_id=new_item.user_id,
                    source_id=new_item.id,
                    target_id=target.id,
                    relation_type=RelationType.SIMILAR,
                    weight=float(round(sim, 3)),
                    confidence=float(round(sim, 3)),
                    created_at=now,
                    last_activated_at=now,
                    activation_count=1,
                    metadata={"cosine_similarity": float(round(sim, 3))}
                )
                new_relations.append(rel)

        # 2. Universal Anchor Linking (ENTITY) — capped to top 5 strongest matches to prevent O(N^2) edge explosion
        if new_item.anchors:
            new_who = set(w.lower() for w in new_item.anchors.who)
            new_where = set(w.lower() for w in new_item.anchors.where)
            new_when = set(w.lower() for w in new_item.anchors.when)
            new_what = set(w.lower() for w in new_item.anchors.what)

            entity_candidates: List[Tuple[MemoryItem, int, Dict[str, List[str]]]] = []
            for target in existing_active:
                if not target.anchors:
                    continue
                
                shared_who = new_who.intersection(set(w.lower() for w in target.anchors.who))
                shared_where = new_where.intersection(set(w.lower() for w in target.anchors.where))
                shared_when = new_when.intersection(set(w.lower() for w in target.anchors.when))
                shared_what = new_what.intersection(set(w.lower() for w in target.anchors.what))

                total_shared = len(shared_who) + len(shared_where) + len(shared_when) + len(shared_what)
                if total_shared > 0:
                    shared_details = {
                        "shared_who": list(shared_who),
                        "shared_where": list(shared_where),
                        "shared_when": list(shared_when),
                        "shared_what": list(shared_what),
                    }
                    entity_candidates.append((target, total_shared, shared_details))

            entity_candidates.sort(key=lambda x: x[1], reverse=True)
            for target, total_shared, shared_details in entity_candidates[:5]:
                confidence = min(1.0, 0.7 + 0.1 * total_shared)
                rel = MemoryRelation(
                    id=str(uuid.uuid4()),
                    user_id=new_item.user_id,
                    source_id=new_item.id,
                    target_id=target.id,
                    relation_type=RelationType.ENTITY,
                    weight=float(round(confidence, 3)),
                    confidence=float(round(confidence, 3)),
                    created_at=now,
                    last_activated_at=now,
                    activation_count=1,
                    metadata=shared_details
                )
                new_relations.append(rel)

        # 3. Session & Chronology Linking (PRECEDES / TEMPORAL)
        if new_item.session_id:
            same_session = [m for m in existing_active if m.session_id == new_item.session_id]
            if same_session:
                # Link to the most recent memory in this session
                same_session.sort(key=lambda m: m.created_at, reverse=True)
                prev_mem = same_session[0]
                rel = MemoryRelation(
                    id=str(uuid.uuid4()),
                    user_id=new_item.user_id,
                    source_id=prev_mem.id,
                    target_id=new_item.id,
                    relation_type=RelationType.PRECEDES,
                    weight=1.0,
                    confidence=0.95,
                    created_at=now,
                    last_activated_at=now,
                    activation_count=1,
                    metadata={"session_id": new_item.session_id}
                )
                new_relations.append(rel)

        # 4. Explicit ID Cross-Reference Linking (CAUSAL or SUPERSEDES)
        #    When one record verbatim cites another record's identifier
        #    (e.g. an approval record citing an ADR/RFC/PR ID), connect them with
        #    a typed edge: SUPERSEDES for replacement branches, CAUSAL for active refs.
        new_ids = self._extract_identifier_values(new_item, identity_keys=identity_keys)
        new_text = new_item.content or ""
        linked_ref_pairs: Set[str] = set()
        for target in existing_active:
            target_text = target.content or ""
            matched_ref: Optional[str] = None
            rel_type = RelationType.CAUSAL
            edge_src, edge_dst = new_item.id, target.id
            src_item, dst_item = new_item, target
            for ref in self._extract_identifier_values(target, identity_keys=identity_keys):
                if self._contains_ref_token(new_text, ref):
                    matched_ref = ref
                    rel_type = self._classify_id_reference(new_text, ref)
                    edge_src, edge_dst = new_item.id, target.id
                    src_item, dst_item = new_item, target
                    break
            if not matched_ref:
                for ref in new_ids:
                    if self._contains_ref_token(target_text, ref):
                        matched_ref = ref
                        rel_type = self._classify_id_reference(target_text, ref)
                        edge_src, edge_dst = target.id, new_item.id
                        src_item, dst_item = target, new_item
                        break
            if matched_ref and target.id not in linked_ref_pairs:
                # Enforce optional revision & content_sha256 binding and resolve
                # active vs supersedes edges per structured occurrence (so one record
                # can approve `doc/x r2` and supersede `doc/x r1` accurately).
                should_link, resolved_rel = self._resolve_structured_ref_relation(
                    src_item, dst_item, matched_ref, identity_keys=identity_keys
                )
                if not should_link:
                    continue
                if resolved_rel is not None:
                    rel_type = resolved_rel
                linked_ref_pairs.add(target.id)
                is_supersede = (rel_type == RelationType.SUPERSEDES)
                ref_kind = "supersedes" if is_supersede else "reference"
                # Safe-by-default allowlist: if dst_item is approved, only an
                # explicitly approved src_item may create a SUPERSEDES edge.
                if is_supersede and not self.can_supersede(src_item, dst_item):
                    rel_type = RelationType.CAUSAL
                    is_supersede = False
                    ref_kind = "proposed_supersedes"
                new_relations.append(MemoryRelation(
                    id=str(uuid.uuid4()),
                    user_id=new_item.user_id,
                    source_id=edge_src,
                    target_id=edge_dst,
                    relation_type=rel_type,
                    weight=0.9 if is_supersede else 1.0,
                    confidence=1.0,
                    created_at=now,
                    last_activated_at=now,
                    activation_count=1,
                    metadata={"explicit_ref": matched_ref, "ref_kind": ref_kind}
                ))

        # Batch persist the newly created relations
        if new_relations:
            self.storage.add_relations(new_relations)
            self.invalidate_cache(new_item.user_id)

        return new_relations

    def build_networkx_graph(self, user_id: str):
        """Construct (or return cached) in-memory NetworkX graph from SQLite storage."""
        if nx is None:
            return None

        cached = self._graph_cache.get(user_id)
        if cached is not None:
            return cached

        G = nx.DiGraph()
        relations = self.get_relations_cached(user_id)
        for r in relations:
            rel_type_str = r.relation_type.value if hasattr(r.relation_type, "value") else str(r.relation_type)
            G.add_edge(
                r.source_id,
                r.target_id,
                id=r.id,
                relation_type=rel_type_str,
                weight=r.weight,
                confidence=r.confidence,
                activation_count=r.activation_count
            )
            # Add reverse edge for bidirectional associative flow
            G.add_edge(
                r.target_id,
                r.source_id,
                id=r.id,
                relation_type=rel_type_str,
                weight=r.weight * 0.9,  # slight asymmetry for reverse traversal
                confidence=r.confidence,
                activation_count=r.activation_count
            )
        self._graph_cache[user_id] = G
        return G

    def spreading_activation(
        self,
        user_id: str,
        seed_scores: Dict[str, float],
        max_hops: int = 2,
        decay: float = 0.75
    ) -> Dict[str, Tuple[float, int, str]]:
        """
        Execute Spreading Activation across the cognitive graph.
        Input: seed_scores: { memory_id: initial_score }
        Output: { memory_id: (activation_score, hop_distance, via_relation) }
        """
        if not seed_scores or max_hops <= 0:
            return {}

        results: Dict[str, Tuple[float, int, str]] = {}
        # Track best energy and shortest hop per node
        activated_energy: Dict[str, float] = dict(seed_scores)
        # Track strongest incoming neighbor activation separately so seed nodes
        # still receive support from higher-scoring neighbors (instead of being
        # penalized relative to non-seed hop=1 nodes).
        incoming_energy: Dict[str, float] = {}
        hop_map: Dict[str, int] = {k: 0 for k in seed_scores}
        via_map: Dict[str, str] = {k: "seed" for k in seed_scores}

        # Track directed edge polarity identically for both NetworkX and pure-Python paths:
        # Never boost a replaced/superseded target by traversing forward along SUPERSEDES.
        # Reverse traversal (replaced target -> superseding record) IS allowed so hitting
        # an old note surfaces its replacement record.
        # Explicit ID citation edges (CAUSAL) outweigh fuzzy ENTITY/SIMILAR overlap.
        edge_type_mult = {
            "CAUSAL": 1.0,
            "SUPERSEDES": 0.95,
            "CO_RECALLED": 0.50,
            "PRECEDES": 0.50,
            "ENTITY": 0.45,
            "SIMILAR": 0.45,
        }

        def _run_activation_step(get_neighbors_fn):
            current_frontier = set(seed_scores.keys())
            for hop in range(1, max_hops + 1):
                next_frontier: Set[str] = set()
                for u in current_frontier:
                    u_energy = activated_energy.get(u, 0.0)
                    if u_energy <= 0.05:
                        continue
                    for v, w, conf, rel_type, is_reverse in get_neighbors_fn(u):
                        if rel_type == "SUPERSEDES" and not is_reverse:
                            continue
                        type_factor = edge_type_mult.get(rel_type, 0.5)
                        transferred_energy = u_energy * w * conf * decay * type_factor
                        if transferred_energy > incoming_energy.get(v, 0.0):
                            incoming_energy[v] = transferred_energy
                            if hop_map.get(v, 0) == 0:
                                via_map[v] = rel_type
                        if transferred_energy > activated_energy.get(v, 0.0):
                            activated_energy[v] = transferred_energy
                            hop_map[v] = hop
                            via_map[v] = rel_type
                            next_frontier.add(v)
                current_frontier = next_frontier
                if not current_frontier:
                    break

        adj = self._get_adj_cached(user_id)
        _run_activation_step(lambda u: adj.get(u, []))

        for mem_id in set(activated_energy.keys()) | set(incoming_energy.keys()):
            energy = incoming_energy.get(mem_id, 0.0) if hop_map.get(mem_id, 0) == 0 else activated_energy.get(mem_id, 0.0)
            results[mem_id] = (round(energy, 4), hop_map.get(mem_id, 0), via_map.get(mem_id, "direct"))

        return results
