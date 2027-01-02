import os
import json
import re
import logging
import urllib.request
import numpy as np
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Tuple, Union

from memlite.config import MemLiteConfig
from memlite.models import (
    MemoryItem,
    SearchResponse,
    MemorySearchResult,
    MemoryRelation,
    RelationType,
    UniversalAnchors,
    MemoryGraphData,
    utc_now
)
from memlite.storage import SQLiteStorage
from memlite.embeddings import get_embedder
from memlite.retriever import MemoryRetriever
from memlite.extractor import EntityAnchorExtractor
from memlite.classifier import SemanticPrototypeClassifier
from memlite.graph import CognitiveGraphEngine

logger = logging.getLogger("memlite")

class Memory:
    def __init__(
        self,
        user_id: Optional[str] = None,
        config: Optional[MemLiteConfig] = None,
        **kwargs
    ):
        """
        Initialize the MemLite engine.
        
        Args:
            user_id: Default user ID to associate memories with.
            config: Optional custom MemLiteConfig configuration object.
            **kwargs: Inline overrides for MemLiteConfig attributes.
        """
        # Load or create configuration
        if config is None:
            self.config = MemLiteConfig(**kwargs)
        else:
            self.config = config
            
        self.default_user_id = user_id
        
        # Initialize storage, embedding engine, and retriever
        self.storage = SQLiteStorage(self.config.db_path)
        self.embedder = get_embedder(
            provider=self.config.embedding_provider,
            model=self.config.embedding_model,
            openai_api_key=self.config.openai_api_key,
            ollama_base_url=self.config.ollama_base_url
        )
        self.retriever = MemoryRetriever(self.storage, self.embedder, self.config)
        self.classifier = SemanticPrototypeClassifier(self.embedder)

    def _get_user_id(self, user_id: Optional[str]) -> str:
        """Resolve the user ID, defaulting to the instance-level user ID."""
        resolved = user_id or self.default_user_id
        if not resolved:
            raise ValueError("user_id must be provided either in the method call or upon Memory initialization.")
        return resolved

    def _llm_chat(self, prompt: str, system_instruction: str = "") -> Optional[str]:
        """Helper to invoke LLM based on configuration (OpenAI or Ollama)."""
        provider = self.config.embedding_provider.lower()
        
        if provider == "openai":
            try:
                import openai
                if not self.config.openai_api_key:
                    return None
                client = openai.OpenAI(api_key=self.config.openai_api_key)
                messages = []
                if system_instruction:
                    messages.append({"role": "system", "content": system_instruction})
                messages.append({"role": "user", "content": prompt})
                
                model_name = self.config.llm_model or "gpt-4o-mini"
                res = client.chat.completions.create(model=model_name, messages=messages)
                return res.choices[0].message.content
            except Exception as e:
                logger.warning(f"Failed to query OpenAI for intelligence: {e}")
                return None
                
        elif provider == "ollama":
            url = f"{self.config.ollama_base_url.rstrip('/')}/api/chat"
            messages = []
            if system_instruction:
                messages.append({"role": "system", "content": system_instruction})
            messages.append({"role": "user", "content": prompt})
            
            model_name = self.config.llm_model or "llama3"
            payload = json.dumps({
                "model": model_name,
                "messages": messages,
                "stream": False
            }).encode("utf-8")
            
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"}
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as res:
                    response = json.loads(res.read().decode("utf-8"))
                    return response["message"]["content"]
            except Exception as e:
                logger.warning(f"Failed to query Ollama for intelligence: {e}")
                return None
                
        return None

    def _evaluate_memory_with_llm(self, content: str) -> Tuple[float, str]:
        """Evaluate memory using LLM to extract importance and category."""
        system_instruction = (
            "You are an assistant that analyzes text to extract user preferences, facts, and memories. "
            "Respond ONLY with a valid JSON object matching this schema: "
            '{"importance": <float between 0.0 and 1.0>, "category": <string>}. '
            "Categories MUST be one of: 'Preference', 'Personal', 'Skill', 'Project', 'Temporary', 'General'."
        )
        
        prompt = (
            f"Analyze this memory content: \"{content}\"\n"
            "Determine:\n"
            "1. Importance score (0.0 to 1.0). e.g., allergies = 1.0, address/job/names = 0.9, tools/preferences = 0.8, temporary debugging/daily notes = 0.3.\n"
            "2. Category (Preference, Personal, Skill, Project, Temporary, General).\n"
            "Respond ONLY with the JSON object. Do not include markdown code block formatting."
        )
        
        llm_response = self._llm_chat(prompt, system_instruction)
        if llm_response:
            try:
                cleaned = llm_response.strip().strip("`").strip()
                if cleaned.startswith("json"):
                    cleaned = cleaned[4:].strip()
                parsed = json.loads(cleaned)
                importance = float(parsed.get("importance", 0.5))
                category = str(parsed.get("category", "General"))
                return importance, category
            except Exception as e:
                logger.debug(f"Parsing LLM intelligence response failed: {e}")
                
        return self._heuristic_evaluate(content)

    def _heuristic_evaluate(self, content: str) -> Tuple[float, str]:
        """Classify category and importance using semantic prototypes with declarative weighting."""
        # 1. Semantic Prototype Vector Classification
        category, confidence = self.classifier.classify(content, threshold=0.36)

        # 2. Importance scoring based on domain criticality
        text = content.lower()
        if any(k in text for k in ["allergic", "allergy", "diabetic", "emergency", "must", "never", "critical"]):
            importance = 0.95
        elif category == "Personal":
            importance = 0.85
        elif category == "Preference":
            importance = 0.80
        elif category == "Skill":
            importance = 0.75
        elif category == "Project":
            importance = 0.70
        else:
            importance = 0.50

        return importance, category

    _IDENTITY_KEYS = ("key", "decision_id", "source_id", "record_id", "doc_id", "adr_id", "id", "slug", "topic", "name")
    _UPDATE_CUES = (
        "switched to",
        "switch to",
        "replaced with",
        "replaced by",
        "replaces ",
        "instead of",
        "no longer",
        "moved from",
        "moved to",
        "changed to",
        "changed from ",
        "updated to",
        "updated from ",
        "promoted from ",
        "migrated from ",
        "transitioned from ",
        "deprecated",
        "superseded",
        "now uses",
        "now using",
    )
    _NEGATION_CUES = ("no longer", "deprecated", "removed", "not used anymore", "stopped using")
    _UNCERTAIN_RE = re.compile(
        r"\b(?:might|maybe|possibly|perhaps|potentially|tentative|considering|could\s+be|may\s+(?:switch|move|change|downgrade|upgrade|use|be)|not\s+decided|eventually)\b",
        re.IGNORECASE,
    )
    _PROJECT_PREFIX_RE = re.compile(r"\bproject\s+([a-z][a-z0-9\-_]{1,24})\b", re.IGNORECASE)
    _PROJECT_SUFFIX_RE = re.compile(r"\b([a-z][a-z0-9\-_]{1,24})\s+project\b", re.IGNORECASE)
    _GENERIC_PROJECT_WORDS = {
        "the", "this", "that", "our", "my", "your", "their", "a", "an",
        "for", "in", "of", "on", "to", "with", "from", "by", "at",
        "new", "old", "same", "each", "every", "other", "one", "main",
        "owner", "is", "are", "was", "were", "has", "have", "runs", "uses",
    }
    _ENV_WORDS = (
        "production", "prod", "staging", "stage", "testing", "test",
        "dev", "development", "local", "ci", "sandbox", "demo",
    )
    _SCOPE_WORDS = (
        "analytics", "reporting", "batch", "offline", "mobile",
        "desktop", "internal", "admin", "legacy", "maintenance", "greenfield",
        "debugging", "payments",
    )
    _OPPOSING_PAIRS = (
        ("dark", "light"),
        ("enable", "disable"),
        ("enabled", "disabled"),
        ("allow", "forbid"),
        ("allow", "ban"),
        ("allow", "never"),
        ("true", "false"),
        ("sync", "async"),
    )

    @classmethod
    def _extract_record_identity(
        cls,
        item: MemoryItem,
        identity_keys: Optional[List[str]] = None,
    ) -> Optional[str]:
        """Extract an explicit record identity key from metadata or JSON content.

        Caller-supplied identity_keys are checked before MemLite's built-in defaults.
        """
        keys = tuple(dict.fromkeys(list(identity_keys or ()) + list(cls._IDENTITY_KEYS)))
        meta = item.metadata or {}
        for k in keys:
            val = meta.get(k)
            if val is not None and str(val).strip():
                return f"{k}:{str(val).strip().lower()}"

        text = (item.content or "").strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                return None
            if isinstance(parsed, dict):
                for k in keys:
                    val = parsed.get(k)
                    if val is not None and str(val).strip():
                        return f"{k}:{str(val).strip().lower()}"
        return None

    @classmethod
    def _has_update_signal(cls, new_text: str, old_text: str) -> bool:
        """Return True if the new memory reads like an update or contradiction of the old one."""
        new_lower = (new_text or "").lower()
        old_lower = (old_text or "").lower()
        if any(cue in new_lower for cue in cls._UPDATE_CUES):
            return True
        for a, b in cls._OPPOSING_PAIRS:
            if (a in new_lower and b in old_lower) or (b in new_lower and a in old_lower):
                return True
        return False

    @classmethod
    def _extract_prose_text(cls, content: str) -> str:
        """Return prose text without JSON wrapper keys (e.g. metadata keys like 'test_id')."""
        raw = (content or "").strip()
        if raw.startswith("{") and raw.endswith("}"):
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                return raw
            if isinstance(parsed, dict):
                parts = [
                    str(parsed[k]) for k in ("title", "body", "content", "text", "summary")
                    if k in parsed and parsed[k] is not None
                ]
                if parts:
                    return " ".join(parts)
        return raw

    _FROM_TO_RE = re.compile(
        r"\b(?:changed|updated|promoted|migrated|moved|transitioned|switched)\s+from\s+([a-z0-9][a-z0-9\s\.\-\/]{1,40}?)\s+to\s+([a-z0-9][a-z0-9\s\.\-\/]{1,40}?)(?:[.,;]|$)",
        re.IGNORECASE,
    )

    @classmethod
    def _has_disjoint_scope(cls, new_text: str, old_text: str) -> bool:
        """Return True when the two memories clearly target different scopes/environments.

        Example: an analytics/reporting exception should coexist with a production fact
        instead of overwriting it.
        """
        new_lower = cls._extract_prose_text(new_text).lower()
        old_lower = cls._extract_prose_text(old_text).lower()
        if any(neg in new_lower for neg in cls._NEGATION_CUES):
            return False
        new_tokens = set(re.findall(r"[a-z]+", new_lower))
        old_tokens = set(re.findall(r"[a-z]+", old_lower))
        # Disjoint environments (e.g. 'production' vs 'staging') for the same service
        # must ALWAYS coexist, even when both share service words like 'payments'.
        new_envs = {w for w in cls._ENV_WORDS if w in new_tokens}
        old_envs = {w for w in cls._ENV_WORDS if w in old_tokens}
        if new_envs and old_envs and new_envs.isdisjoint(old_envs):
            return True
        new_scopes = {w for w in cls._SCOPE_WORDS if w in new_tokens}
        old_scopes = {w for w in cls._SCOPE_WORDS if w in old_tokens}
        # Disjoint explicit scopes (e.g. 'analytics' vs 'reporting') -> do not overwrite
        if new_scopes and old_scopes and new_scopes.isdisjoint(old_scopes):
            return True
        # Disjoint named projects (e.g. 'project Red' vs 'project Blue') -> do not overwrite
        new_projects = {
            w for w in (cls._PROJECT_PREFIX_RE.findall(new_lower) + cls._PROJECT_SUFFIX_RE.findall(new_lower))
            if w not in cls._GENERIC_PROJECT_WORDS
        }
        old_projects = {
            w for w in (cls._PROJECT_PREFIX_RE.findall(old_lower) + cls._PROJECT_SUFFIX_RE.findall(old_lower))
            if w not in cls._GENERIC_PROJECT_WORDS
        }
        if new_projects and old_projects and new_projects.isdisjoint(old_projects):
            return True
        # New memory introduces a narrower leading scope ("For <scope> ...") absent from old
        all_scope_words = cls._ENV_WORDS + cls._SCOPE_WORDS
        lead_match = re.match(r"^\s*(?:for|in|during)\s+([a-z0-9\s\-]{3,40}?)[,;]", new_lower)
        if lead_match:
            lead_scopes = {w for w in all_scope_words if w in re.findall(r"[a-z]+", lead_match.group(1))}
            if lead_scopes and lead_scopes.isdisjoint(old_tokens):
                return True
        return False

    @classmethod
    def _should_supersede(
        cls,
        new_item: MemoryItem,
        existing: MemoryItem,
        sim: float,
        identity_keys: Optional[List[str]] = None,
    ) -> bool:
        """Decide whether new_item should supersede existing.

        Avoids retiring valid sibling decisions on the same topic just because
        their embeddings cluster above 0.85 on smaller models like bge-small.
        """
        # 0. Safe-by-default allowlist: an approved record can ONLY be replaced
        #    by another explicitly approved record; unapproved drafts cannot
        #    replace active records either.
        if not CognitiveGraphEngine.can_supersede(new_item, existing):
            return False

        # 1. Explicit caller directive
        if (new_item.metadata or {}).get("supersedes_id") == existing.id:
            return True

        # 1b. Explicit scope contract comparison (before any heuristic fallback)
        new_scope = str((new_item.metadata or {}).get("scope") or "").strip().lower()
        old_scope = str((existing.metadata or {}).get("scope") or "").strip().lower()
        if new_scope and old_scope and new_scope != old_scope:
            return False

        # 2. Structured record identity comparison
        new_id = cls._extract_record_identity(new_item, identity_keys=identity_keys)
        old_id = cls._extract_record_identity(existing, identity_keys=identity_keys)
        if new_id is not None and old_id is not None:
            if new_id != old_id:
                return False
            return (new_item.content or "").strip() != (existing.content or "").strip()

        # 3. Unkeyed prose: check scope compatibility first.
        if cls._has_disjoint_scope(new_item.content, existing.content):
            return False

        new_prose = cls._extract_prose_text(new_item.content)
        old_prose = cls._extract_prose_text(existing.content)

        # Tentative / speculative statements must not overwrite established facts
        if cls._UNCERTAIN_RE.search(new_prose) and not cls._UNCERTAIN_RE.search(old_prose):
            return False

        # If the new memory explicitly says "changed/moved/switched from X to Y",
        # supersede the memory that contains X even if the auto-classifier assigned
        # slightly different categories (e.g. Personal vs Preference), while protecting
        # unrelated sibling facts that do not contain X.
        from_to = cls._FROM_TO_RE.search(new_prose)
        if from_to:
            old_val = from_to.group(1).strip().lower()
            if old_val and len(old_val) >= 3 and old_val in old_prose.lower() and sim >= 0.70:
                return True
            if sim < 0.92:
                return False

        if new_item.category != existing.category:
            return False
        if sim >= 0.92:
            return True
        if sim >= 0.82 and cls._has_update_signal(new_prose, old_prose):
            return True
        return False

    def add(
        self,
        content: str,
        user_id: Optional[str] = None,
        importance: Optional[float] = None,
        category: Optional[str] = None,
        tags: Optional[List[str]] = None,
        anchors: Optional[Union[UniversalAnchors, Dict[str, Any]]] = None,
        session_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        update_existing: bool = False,
        identity_key: Optional[str] = None,
        status: Optional[str] = None,
        scope: Optional[str] = None,
        supersedes_id: Optional[str] = None,
        approved_by: Optional[str] = None,
    ) -> MemoryItem:
        """
        Add a new memory with cognitive auto-linking and universal anchors.
        
        Args:
            content: The text content of the memory.
            user_id: Optional user ID (overrides default).
            importance: Optional manual override for importance score.
            category: Optional manual override for memory category.
            tags: Optional list of tag labels (e.g. ['python', 'theme']).
            anchors: Optional UniversalAnchors (Who, Where, When, What). Auto-extracted if None.
            session_id: Optional session identifier for chronological threading.
            metadata: Optional additional metadata dictionary.
            update_existing: If True, checks for conflicting/duplicate memories and supersedes them.
            identity_key: Optional caller-supplied identity key name (e.g. 'ref', 'ticket_id').
            status: Optional lifecycle status contract (e.g. 'active', 'approved', 'proposed', 'superseded').
            scope: Optional explicit scope contract (e.g. 'production', 'staging', 'global').
            supersedes_id: Optional ID of the specific memory this record explicitly replaces.
            approved_by: Optional approver/verifier label (e.g. 'data-steward', 'release-manager').
        """
        resolved_user_id = self._get_user_id(user_id)
        
        # Generate embedding vector
        try:
            embedding = self.embedder.embed_text(content)
        except Exception as e:
            logger.error(f"Failed to generate embedding for memory: {e}")
            embedding = None
            
        # Determine importance and category
        if importance is None or category is None:
            calc_importance, calc_category = self._evaluate_memory_with_llm(content)
            if importance is None:
                importance = calc_importance
            if category is None:
                category = calc_category

        # Extract Universal Anchors (Who, Where, When, What)
        if anchors is None:
            resolved_anchors = EntityAnchorExtractor.extract_anchors(content)
        elif isinstance(anchors, dict):
            resolved_anchors = UniversalAnchors(**anchors)
        else:
            resolved_anchors = anchors
                
        # Merge explicit write-contract fields into metadata
        resolved_metadata: Dict[str, Any] = dict(metadata or {})
        if status is not None and str(status).strip():
            resolved_metadata["status"] = str(status).strip().lower()
        if scope is not None and str(scope).strip():
            resolved_metadata["scope"] = str(scope).strip()
        if supersedes_id is not None and str(supersedes_id).strip():
            resolved_metadata["supersedes_id"] = str(supersedes_id).strip()
        if approved_by is not None and str(approved_by).strip():
            resolved_metadata["approved_by"] = str(approved_by).strip()

        # Create new memory item
        item = MemoryItem(
            user_id=resolved_user_id,
            content=content,
            embedding=embedding,
            importance=importance,
            category=category,
            tags=tags or [],
            anchors=resolved_anchors,
            session_id=session_id,
            metadata=resolved_metadata
        )

        existing_candidates = self.storage.get_all_memories(user_id=resolved_user_id, include_archived=False)
        effective_keys: List[str] = list(self.config.identity_keys or [])
        if identity_key and identity_key not in effective_keys:
            effective_keys = [identity_key] + effective_keys

        # Explicit supersedes_id contract uses the safe-by-default allowlist:
        # if the target is approved, only an explicitly approved replacement can archive it.
        explicit_supersedes = resolved_metadata.get("supersedes_id")
        if explicit_supersedes:
            for existing in existing_candidates:
                if existing.id == explicit_supersedes and existing.id != item.id:
                    if not self.retriever.graph_engine.can_supersede(item, existing):
                        # Record the proposed link non-destructively without archiving
                        # or demoting the existing approved/active record.
                        self.storage.add_relation(MemoryRelation(
                            user_id=resolved_user_id,
                            source_id=item.id,
                            target_id=existing.id,
                            relation_type=RelationType.CAUSAL,
                            weight=0.5,
                            confidence=1.0,
                            metadata={"explicit_contract": True, "ref_kind": "proposed_supersedes"}
                        ))
                        logger.info(
                            f"Skipped archiving '{existing.id}': replacement '{item.id}' lacks authority"
                        )
                    else:
                        self.storage.supersede_memory(existing.id, item.id)
                        self.storage.add_relation(MemoryRelation(
                            user_id=resolved_user_id,
                            source_id=item.id,
                            target_id=existing.id,
                            relation_type=RelationType.SUPERSEDES,
                            weight=1.0,
                            confidence=1.0,
                            metadata={"explicit_contract": True}
                        ))
                        logger.info(f"Explicitly superseded memory '{existing.id}' with '{item.id}'")

        # Contradiction / Supersede detection if enabled
        if update_existing:
            new_stripped = (item.content or "").strip()
            for existing in existing_candidates:
                if existing.id == item.id or existing.id == explicit_supersedes:
                    continue
                # True idempotency: if the same identity key already exists with
                # identical content (ignoring outer whitespace) and scope, return it
                # without creating a duplicate active record or extra graph edges.
                new_rec_id = self._extract_record_identity(item, identity_keys=effective_keys or None)
                old_rec_id = self._extract_record_identity(existing, identity_keys=effective_keys or None)
                if new_rec_id is not None and old_rec_id == new_rec_id:
                    new_scope = str((item.metadata or {}).get("scope") or "").strip().lower()
                    old_scope = str((existing.metadata or {}).get("scope") or "").strip().lower()
                    if (new_scope == old_scope or not (new_scope and old_scope)) and (existing.content or "").strip() == new_stripped:
                        return existing
                sim = 0.0
                if embedding is not None and existing.embedding is not None:
                    sim = self.retriever._cosine_similarity(embedding, existing.embedding)
                if self._should_supersede(item, existing, sim, identity_keys=effective_keys or None):
                    self.storage.supersede_memory(existing.id, item.id)
                    # Create explicit SUPERSEDES relation in knowledge graph
                    self.storage.add_relation(MemoryRelation(
                        user_id=resolved_user_id,
                        source_id=item.id,
                        target_id=existing.id,
                        relation_type=RelationType.SUPERSEDES,
                        weight=1.0,
                        confidence=1.0,
                        metadata={"similarity": float(round(sim, 3))}
                    ))
                    logger.info(f"Superseded memory '{existing.content}' with '{item.content}' (sim={sim:.2f})")
        
        self.storage.add_memory(item)

        # Forge cognitive edges (SIMILAR, ENTITY, PRECEDES, explicit ID cross-refs)
        try:
            self.retriever.graph_engine.auto_link_new_memory(
                new_item=item,
                existing_memories=existing_candidates,
                sim_calc_fn=self.retriever._cosine_similarity,
                identity_keys=effective_keys or None
            )
        except Exception as e:
            logger.debug(f"Auto-linking memory failed: {e}")

        self.retriever.invalidate_cache(resolved_user_id)
        return item

    def add_batch(
        self,
        items: List[Union[str, Dict[str, Any]]],
        user_id: Optional[str] = None,
        session_id: Optional[str] = None
    ) -> List[MemoryItem]:
        """
        Add multiple memories in batch for fast ingestion with cognitive anchor extraction.
        """
        resolved_user_id = self._get_user_id(user_id)
        if not items:
            return []

        # Parse contents
        texts: List[str] = []
        parsed_entries: List[Dict[str, Any]] = []

        for item in items:
            if isinstance(item, str):
                texts.append(item)
                parsed_entries.append({"content": item})
            elif isinstance(item, dict):
                content = item.get("content", "")
                texts.append(content)
                parsed_entries.append(item)

        # Batch embed
        try:
            embeddings = self.embedder.embed_batch(texts)
        except Exception as e:
            logger.error(f"Batch embedding failed: {e}")
            embeddings = [None] * len(texts)

        memory_items: List[MemoryItem] = []
        for i, entry in enumerate(parsed_entries):
            content = entry["content"]
            imp = entry.get("importance")
            cat = entry.get("category")
            if imp is None or cat is None:
                calc_imp, calc_cat = self._heuristic_evaluate(content)
                imp = imp or calc_imp
                cat = cat or calc_cat

            anchors_val = entry.get("anchors")
            if anchors_val is None:
                resolved_anchors = EntityAnchorExtractor.extract_anchors(content)
            elif isinstance(anchors_val, dict):
                resolved_anchors = UniversalAnchors(**anchors_val)
            else:
                resolved_anchors = anchors_val

            m_item = MemoryItem(
                user_id=resolved_user_id,
                content=content,
                embedding=embeddings[i] if i < len(embeddings) else None,
                importance=imp,
                category=cat,
                tags=entry.get("tags", []),
                anchors=resolved_anchors,
                session_id=entry.get("session_id", session_id),
                metadata=entry.get("metadata", {})
            )
            memory_items.append(m_item)

        self.storage.add_memories_batch(memory_items)

        # Auto-link batch memories against each other and existing memories
        existing = self.storage.get_all_memories(user_id=resolved_user_id, include_archived=False)
        batch_identity_keys = list(self.config.identity_keys or []) or None
        for m_item in memory_items:
            try:
                self.retriever.graph_engine.auto_link_new_memory(
                    new_item=m_item,
                    existing_memories=existing,
                    sim_calc_fn=self.retriever._cosine_similarity,
                    identity_keys=batch_identity_keys
                )
            except Exception:
                pass

        self.retriever.invalidate_cache(resolved_user_id)
        return memory_items

    _ABSTAIN_STOPWORDS = frozenset({
        "a", "an", "and", "are", "as", "at", "be", "before", "after", "by",
        "can", "did", "do", "does", "for", "from", "had", "has", "have",
        "how", "in", "is", "it", "its", "many", "may", "must", "not", "of",
        "on", "only", "or", "our", "per", "should", "that", "the", "this",
        "to", "use", "used", "uses", "we", "what", "when", "where", "which",
        "who", "will", "with", "would", "you", "your",
    })

    @classmethod
    def _extract_query_terms(cls, query: str) -> Tuple[List[str], List[str]]:
        """Return (content_terms, identifier_terms) from a query string."""
        raw_tokens = re.findall(r"[A-Za-z0-9_./:-]+", query)
        content_terms: List[str] = []
        id_terms: List[str] = []
        for tok in raw_tokens:
            cleaned = tok.strip(".,;:!?()[]{}\"'").lower()
            if not cleaned or len(cleaned) < 2:
                continue
            if cleaned in cls._ABSTAIN_STOPWORDS:
                continue
            content_terms.append(cleaned)
            # Treat tokens with identifier punctuation or mixed letters+digits as exact IDs
            has_alpha = any(c.isalpha() for c in cleaned)
            has_digit = any(c.isdigit() for c in cleaned)
            if (has_alpha and has_digit) or any(ch in cleaned for ch in ("_", "/", ":")):
                id_terms.append(cleaned)
        # Deduplicate preserving order
        return list(dict.fromkeys(content_terms)), list(dict.fromkeys(id_terms))

    def _should_abstain(self, query: str, results: List[MemorySearchResult]) -> Tuple[bool, Optional[str]]:
        """
        Decide whether retrieval results are too weak to answer `query`.

        Uses raw un-normalized cosine similarity (`res.similarity`) and real
        query-term coverage rather than pool-relative `res.score`, so unrelated
        queries don't slip through with inflated 0.9+ scores.
        """
        if not results:
            return False, None

        min_sim = self.config.get_abstain_min_similarity()
        if min_sim <= 0.0:
            return False, None

        max_raw_sim = max(float(r.similarity or 0.0) for r in results)
        if max_raw_sim >= min_sim:
            return False, None

        content_terms, id_terms = self._extract_query_terms(query)
        if not content_terms:
            return True, "no_relevant_memory"

        # Check top retrieved results (not just #1, since graph companion could sit at #1)
        combined_text = " ".join((r.content or "").lower() for r in results[:2])

        # Exact identifier/symbol match bypasses the raw semantic floor
        for id_tok in id_terms:
            if id_tok in combined_text:
                return False, None

        # Meaningful lexical coverage bypasses the floor for short/exact keyword lookups
        matched = sum(
            1 for term in content_terms
            if re.search(rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])", combined_text)
        )
        coverage = matched / len(content_terms)
        if coverage >= self.config.abstain_min_keyword_coverage:
            return False, None

        return True, "low_relevance"

    def search(
        self,
        query: str,
        user_id: Optional[str] = None,
        k: int = 5,
        category: Optional[Union[str, List[str]]] = None,
        tags: Optional[List[str]] = None,
        metadata_filters: Optional[Dict[str, Any]] = None,
        dedup: bool = False,
        dedup_threshold: float = 0.88,
        graph_hops: int = 1,
        graph_weight: float = 0.15,
        reinforce_hebbian: bool = True,
        abstain: Optional[bool] = None
    ) -> Dict[str, Any]:
        """
        Search for relevant memories with hybrid keyword + vector retrieval + cognitive spreading activation.
        """
        resolved_user_id = self._get_user_id(user_id)
        results = self.retriever.retrieve(
            user_id=resolved_user_id,
            query=query,
            k=k,
            category=category,
            tags=tags,
            metadata_filters=metadata_filters,
            dedup=dedup,
            dedup_threshold=dedup_threshold,
            graph_hops=graph_hops,
            graph_weight=graph_weight,
            reinforce_hebbian=reinforce_hebbian
        )

        use_abstention = self.config.abstention_enabled if abstain is None else abstain
        if use_abstention and results:
            should_abstain, reason = self._should_abstain(query, results)
            if should_abstain:
                response = SearchResponse(
                    memories=[],
                    confidence=0.0,
                    details=[],
                    abstained=True,
                    abstain_reason=reason,
                )
                return response.model_dump()

        memories = [res.content for res in results]
        confidence = float(round(results[0].score, 2)) if results else 0.0

        response = SearchResponse(
            memories=memories,
            confidence=confidence,
            details=results,
            abstained=False,
            abstain_reason=None,
        )
        return response.model_dump()

    def retrieve(
        self,
        query: str,
        user_id: Optional[str] = None,
        k: int = 5,
        category: Optional[Union[str, List[str]]] = None,
        tags: Optional[List[str]] = None,
        metadata_filters: Optional[Dict[str, Any]] = None,
        dedup: bool = False,
        graph_hops: int = 1,
        graph_weight: float = 0.15,
        reinforce_hebbian: bool = True
    ) -> Dict[str, Any]:
        """Alias for search() method with cognitive graph options."""
        return self.search(
            query=query,
            user_id=user_id,
            k=k,
            category=category,
            tags=tags,
            metadata_filters=metadata_filters,
            dedup=dedup,
            graph_hops=graph_hops,
            graph_weight=graph_weight,
            reinforce_hebbian=reinforce_hebbian
        )

    def get_all(
        self,
        user_id: Optional[str] = None,
        include_archived: bool = False,
        category: Optional[Union[str, List[str]]] = None,
        tags: Optional[List[str]] = None,
        metadata_filters: Optional[Dict[str, Any]] = None
    ) -> List[MemoryItem]:
        """Fetch all stored memories matching filters."""
        resolved_user_id = user_id or self.default_user_id
        return self.storage.get_all_memories(
            user_id=resolved_user_id,
            include_archived=include_archived,
            category=category,
            tags=tags,
            metadata_filters=metadata_filters
        )

    def delete(self, memory_id: str, user_id: Optional[str] = None):
        """Delete a memory by its ID."""
        self.storage.delete_memory(memory_id)
        if user_id:
            self.retriever.invalidate_cache(user_id)
        else:
            self.retriever._index_cache.clear()

    def clear(self, user_id: Optional[str] = None):
        """Clear all memories, optionally filtered by user_id."""
        resolved_user_id = user_id or self.default_user_id
        self.storage.clear_memories(resolved_user_id)
        if resolved_user_id:
            self.retriever.invalidate_cache(resolved_user_id)
        else:
            self.retriever._index_cache.clear()

    def cleanup(self, user_id: Optional[str] = None) -> int:
        """
        Run category-aware forgetting cleanup. Scans memories and archives decayed items.
        
        Returns:
            Number of archived memories.
        """
        resolved_user = user_id or self.default_user_id
        memories = self.storage.get_all_memories(user_id=resolved_user, include_archived=False)
        now = utc_now()
        archived_count = 0
        
        for item in memories:
            decay_rate = self.config.get_decay_rate(item.category)
            time_diff = (now - item.last_accessed).total_seconds() / 86400.0
            decayed_score = item.importance * float(np.exp(-decay_rate * time_diff))

            if decayed_score < self.config.archive_threshold:
                self.storage.archive_memory(item.id)
                archived_count += 1
                
        if archived_count > 0:
            if resolved_user:
                self.retriever.invalidate_cache(resolved_user)
            else:
                self.retriever._index_cache.clear()
                
        return archived_count

    def approve(
        self,
        memory_id: str,
        approved_by: Optional[str] = None,
        revision: Optional[str] = None,
        content_sha256: Optional[str] = None,
    ) -> Optional[MemoryItem]:
        """Explicitly mark a stored memory as approved with optional provenance.

        Lifecycle invariants:
        - Refuses to resurrect a memory that has already been superseded
          (raises ValueError).
        - If this memory was previously stored as an unapproved replacement
          (`supersedes_id` metadata or `proposed_supersedes` CAUSAL edge),
          completes the supersession now by archiving the target and adding
          a `SUPERSEDES` edge.
        """
        current = self.storage.get_memory(memory_id)
        if current is None:
            return None
        if current.superseded_by is not None:
            raise ValueError(
                f"Cannot approve memory '{memory_id}': already superseded by '{current.superseded_by}'"
            )

        updates: Dict[str, Any] = {
            "status": "approved",
            "approved_at": utc_now().isoformat(),
        }
        if approved_by is not None and str(approved_by).strip():
            updates["approved_by"] = str(approved_by).strip()
        if revision is not None and str(revision).strip():
            updates["revision"] = str(revision).strip()
        if content_sha256 is not None and str(content_sha256).strip():
            updates["content_sha256"] = str(content_sha256).strip().lower()
        updated = self.storage.update_memory_metadata(memory_id, updates, is_archived=False)
        if updated:
            # Complete any deferred supersession recorded while this item was unapproved
            pending_targets: List[str] = []
            meta_sup = (updated.metadata or {}).get("supersedes_id")
            if meta_sup and str(meta_sup).strip():
                pending_targets.append(str(meta_sup).strip())
            try:
                rels = self.storage.get_relations(user_id=updated.user_id)
            except Exception:
                rels = []
            existing_sup_targets = {
                r.target_id
                for r in rels
                if r.source_id == updated.id
                and (r.relation_type.value if hasattr(r.relation_type, "value") else str(r.relation_type)) == "SUPERSEDES"
            }
            for r in rels:
                rel_name = r.relation_type.value if hasattr(r.relation_type, "value") else str(r.relation_type)
                if (
                    rel_name == "CAUSAL"
                    and r.source_id == updated.id
                    and (r.metadata or {}).get("ref_kind") == "proposed_supersedes"
                    and r.target_id not in pending_targets
                ):
                    pending_targets.append(r.target_id)

            for target_id in pending_targets:
                if target_id == updated.id:
                    continue
                target = self.storage.get_memory(target_id)
                if target is None or target.is_archived or target.superseded_by is not None:
                    continue
                if not CognitiveGraphEngine.can_supersede(updated, target):
                    continue
                self.storage.supersede_memory(target.id, updated.id)
                if target.id not in existing_sup_targets:
                    self.storage.add_relation(MemoryRelation(
                        user_id=updated.user_id,
                        source_id=updated.id,
                        target_id=target.id,
                        relation_type=RelationType.SUPERSEDES,
                        weight=1.0,
                        confidence=1.0,
                        metadata={"explicit_contract": True, "deferred_approval": True},
                    ))
                    logger.info(
                        f"Completed deferred supersession: '{target.id}' superseded by approved '{updated.id}'"
                    )

            self.retriever.invalidate_cache(updated.user_id)
        return updated

    def revoke(
        self,
        memory_id: str,
        reason: Optional[str] = None,
        archive: bool = True,
    ) -> Optional[MemoryItem]:
        """Explicitly revoke a memory (marks status='revoked' and archives by default)."""
        updates: Dict[str, Any] = {
            "status": "revoked",
            "revoked_at": utc_now().isoformat(),
        }
        if reason is not None and str(reason).strip():
            updates["revoked_reason"] = str(reason).strip()
        updated = self.storage.update_memory_metadata(
            memory_id, updates, is_archived=True if archive else None
        )
        if updated:
            self.retriever.invalidate_cache(updated.user_id)
        return updated

    def supersede(
        self,
        old_id: str,
        new_content: str,
        user_id: Optional[str] = None,
        approved_by: Optional[str] = None,
        status: Optional[str] = "approved",
        scope: Optional[str] = None,
        **kwargs,
    ) -> MemoryItem:
        """Create a replacement memory linked explicitly to `old_id`.

        Enforces MemLite's safe-by-default allowlist: if `old_id` is marked
        'approved', only an explicitly 'approved' replacement will archive it.
        """
        return self.add(
            content=new_content,
            user_id=user_id,
            supersedes_id=old_id,
            approved_by=approved_by,
            status=status,
            scope=scope,
            **kwargs,
        )

    def consolidate(self, user_id: Optional[str] = None) -> List[str]:
        """
        Consolidate and summarize active micro-memories into coherent profile summaries.
        
        Returns:
            List of new consolidated memory strings.
        """
        resolved_user = self._get_user_id(user_id)
        active_memories = self.storage.get_all_memories(user_id=resolved_user, include_archived=False)
        if len(active_memories) < 2:
            return []

        # Group contents by category
        by_category: Dict[str, List[MemoryItem]] = {}
        for m in active_memories:
            by_category.setdefault(m.category, []).append(m)

        consolidated_facts: List[str] = []
        for cat, items in by_category.items():
            if len(items) < 2:
                continue

            joined_text = "\n".join(f"- {item.content}" for item in items)
            system_instruction = (
                f"You are an expert memory synthesis agent. Analyze these user facts in category '{cat}'. "
                "Synthesize them into concise, non-redundant core knowledge statements. "
                "Respond ONLY as a JSON list of strings, for example: [\"User uses Python with FastAPI\", \"User works on MemLite\"]."
            )
            prompt = f"Consolidate these {cat} memories:\n{joined_text}\nReturn ONLY the JSON list."

            llm_response = self._llm_chat(prompt, system_instruction)
            if llm_response:
                try:
                    cleaned = llm_response.strip().strip("`").strip()
                    if cleaned.startswith("json"):
                        cleaned = cleaned[4:].strip()
                    facts = json.loads(cleaned)
                    if isinstance(facts, list) and facts:
                        # Archive older micro-items
                        for it in items:
                            self.storage.archive_memory(it.id)
                        # Add new consolidated facts
                        for fact in facts:
                            if isinstance(fact, str) and fact.strip():
                                self.add(
                                    content=fact.strip(),
                                    user_id=resolved_user,
                                    category=cat,
                                    importance=0.9,
                                    tags=["consolidated"]
                                )
                                consolidated_facts.append(fact.strip())
                except Exception as e:
                    logger.warning(f"Failed to parse consolidation JSON for category {cat}: {e}")

        if consolidated_facts:
            self.retriever.invalidate_cache(resolved_user)
        return consolidated_facts

    def stats(self, user_id: Optional[str] = None) -> Dict[str, Any]:
        """Get summary statistics for stored memories and cognitive relations."""
        resolved_user = user_id or self.default_user_id
        active = self.storage.get_all_memories(user_id=resolved_user, include_archived=False)
        archived = self.storage.get_all_memories(user_id=resolved_user, include_archived=True)
        relations = self.storage.get_relations(user_id=resolved_user)
        
        categories: Dict[str, int] = {}
        tags: Dict[str, int] = {}
        for m in active:
            categories[m.category] = categories.get(m.category, 0) + 1
            for t in m.tags:
                tags[t] = tags.get(t, 0) + 1

        relation_types: Dict[str, int] = {}
        for r in relations:
            r_type = r.relation_type.value if hasattr(r.relation_type, "value") else str(r.relation_type)
            relation_types[r_type] = relation_types.get(r_type, 0) + 1

        return {
            "user_id": resolved_user,
            "active_memories": len(active),
            "total_memories": len(archived),
            "archived_memories": len(archived) - len(active),
            "total_relations": len(relations),
            "relation_types": relation_types,
            "categories": categories,
            "tags": tags,
            "embedding_provider": self.config.embedding_provider,
            "hybrid_search": self.config.hybrid_search,
            "cognitive_graph": True
        }

    def link(
        self,
        source_id: str,
        target_id: str,
        relation_type: Union[RelationType, str] = RelationType.SIMILAR,
        weight: float = 1.0,
        confidence: float = 1.0,
        metadata: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None
    ) -> MemoryRelation:
        """
        Manually link two memory nodes with an explicit cognitive relation.
        """
        resolved_user = self._get_user_id(user_id)
        if isinstance(relation_type, str):
            try:
                rel_enum = RelationType(relation_type.upper())
            except ValueError:
                rel_enum = RelationType.SIMILAR
        else:
            rel_enum = relation_type

        relation = MemoryRelation(
            user_id=resolved_user,
            source_id=source_id,
            target_id=target_id,
            relation_type=rel_enum,
            weight=weight,
            confidence=confidence,
            metadata=metadata or {}
        )
        return self.storage.add_relation(relation)

    def unlink(
        self,
        source_id: str,
        target_id: str,
        user_id: Optional[str] = None
    ) -> bool:
        """Remove relations between two memory nodes."""
        resolved_user = self._get_user_id(user_id)
        return self.storage.delete_relations_between(source_id=source_id, target_id=target_id, user_id=resolved_user)

    def get_relations(
        self,
        user_id: Optional[str] = None,
        memory_id: Optional[str] = None,
        relation_type: Optional[str] = None
    ) -> List[MemoryRelation]:
        """Get cognitive relations, optionally filtered by memory ID or relation type."""
        resolved_user = self._get_user_id(user_id)
        return self.storage.get_relations(user_id=resolved_user, memory_id=memory_id, relation_type=relation_type)

    def get_graph(self, user_id: Optional[str] = None) -> Dict[str, Any]:
        """Get full graph data (nodes and edges) for visualizer or graph analysis."""
        resolved_user = self._get_user_id(user_id)
        graph_data = self.storage.get_graph(user_id=resolved_user)
        return graph_data.model_dump()

    def compress_conversation(
        self,
        messages: List[Dict[str, str]],
        user_id: Optional[str] = None
    ) -> List[str]:
        """
        Compress a multi-turn chat history conversation into a set of concise facts,
        and automatically save them as new memories.
        """
        resolved_user_id = self._get_user_id(user_id)
        
        chat_text = ""
        for msg in messages:
            role = msg.get("role", "user").capitalize()
            content = msg.get("content", "")
            chat_text += f"{role}: {content}\n"
            
        system_instruction = (
            "You are an expert profile compressor. Analyze the chat history and extract key facts about the User "
            "(e.g., preferences, technologies they use, facts they mentioned about themselves). "
            "Respond ONLY as a JSON list of short, independent strings, for example: "
            '["User prefers dark mode", "User coding in Python"]. '
            "If no key facts are found, return an empty list: []."
        )
        
        prompt = (
            f"Extract user profile memories from the following conversation:\n\n{chat_text}\n"
            "Return ONLY the valid JSON list of text strings."
        )
        
        llm_response = self._llm_chat(prompt, system_instruction)
        facts = []
        if llm_response:
            try:
                cleaned = llm_response.strip().strip("`").strip()
                if cleaned.startswith("json"):
                    cleaned = cleaned[4:].strip()
                facts = json.loads(cleaned)
            except Exception as e:
                logger.warning(f"Failed to parse conversation compression JSON: {e}")
                
        if not facts:
            return []
            
        added_memories = []
        for fact in facts:
            if isinstance(fact, str) and fact.strip():
                self.add(fact.strip(), user_id=resolved_user_id)
                added_memories.append(fact.strip())
                
        return added_memories

