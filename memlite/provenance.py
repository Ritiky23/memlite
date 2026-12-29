"""
MemLite Causal File Provenance & Reality Check Engine
Tracks file modifications, diffs with semantic breadcrumbs for large changes (>20 lines),
SHA-256 file hashes, and instant disk freshness verification (Anti-Stale).
"""

import os
import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from typing import List, Dict, Optional, Any, Tuple


def get_git_commit(workspace_root: Optional[str] = None) -> Optional[str]:
    """Return short HEAD commit SHA if inside a git repository, else None."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=workspace_root or os.getcwd(),
            capture_output=True,
            text=True,
            timeout=2,
        )
        sha = res.stdout.strip()
        return sha if res.returncode == 0 and sha else None
    except Exception:
        return None


def _extract_symbol_block(content: str, symbol: str, is_python: bool = False) -> Optional[str]:
    """Extract the declaration block for a symbol without parsing full ASTs."""
    lines = content.replace("\r\n", "\n").split("\n")
    escaped = re.escape(symbol)
    decl_re = re.compile(
        rf"(?:^|\s)(?:def|class|function|const|let|var|interface|type|public|private|protected|static|async|func|fn)\s+{escaped}\b"
        rf"|^\s*{escaped}\s*\("
    )
    start_idx = None
    for idx, line in enumerate(lines):
        if decl_re.search(line):
            start_idx = idx
            break
    if start_idx is None:
        return None

    if is_python:
        base_indent = len(lines[start_idx]) - len(lines[start_idx].lstrip())
        end_idx = start_idx + 1
        while end_idx < len(lines) and end_idx < start_idx + 200:
            raw = lines[end_idx]
            if raw.strip() and not raw.lstrip().startswith("#"):
                indent = len(raw) - len(raw.lstrip())
                if indent <= base_indent:
                    break
            end_idx += 1
        return "\n".join(lines[start_idx:end_idx]).strip()

    # Brace-balanced extraction for TS/JS/Go/Rust/Java/C-like languages
    depth = 0
    seen_brace = False
    end_idx = start_idx
    while end_idx < len(lines) and end_idx < start_idx + 250:
        line = lines[end_idx]
        if "{" in line:
            seen_brace = True
        depth += line.count("{") - line.count("}")
        end_idx += 1
        if seen_brace and depth <= 0:
            break
    if not seen_brace:
        end_idx = min(len(lines), start_idx + 25)
    return "\n".join(lines[start_idx:end_idx]).strip()


def compute_symbol_sha256(abs_path: str, symbol: str) -> Optional[str]:
    """Compute a normalized SHA-256 fingerprint for a single symbol inside a file."""
    if not symbol or not os.path.exists(abs_path) or os.path.isdir(abs_path):
        return None
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        block = _extract_symbol_block(content, symbol, is_python=abs_path.lower().endswith(".py"))
        if not block:
            return None
        return hashlib.sha256(block.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return None


def _resolve_candidate_path(file_path: str, workspace_root: Optional[str]) -> str:
    norm = file_path.replace("/", os.sep).replace("\\", os.sep)
    if os.path.isabs(norm):
        return norm
    base = workspace_root or os.getcwd()
    return os.path.join(base, norm)


def capture_memory_freshness(
    files: List[str],
    symbols: List[str],
    workspace_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Stamp git_commit, file_hashes, and symbol_hashes for a curated memory."""
    root = workspace_root or os.getcwd()
    file_hashes: Dict[str, str] = {}
    symbol_hashes: Dict[str, str] = {}

    for raw_f in (files or [])[:8]:
        norm_f = str(raw_f).replace("\\", "/")
        abs_f = _resolve_candidate_path(norm_f, root)
        if not os.path.exists(abs_f) or os.path.isdir(abs_f):
            continue
        f_sha = ProvenanceTracker.compute_file_sha256(abs_f)
        if f_sha:
            file_hashes[norm_f] = f_sha
        for sym in (symbols or [])[:12]:
            s_sha = compute_symbol_sha256(abs_f, str(sym))
            if s_sha:
                symbol_hashes[f"{norm_f}::{sym}"] = s_sha

    return {
        "git_commit": get_git_commit(root),
        "file_hashes": file_hashes,
        "symbol_hashes": symbol_hashes,
    }


def evaluate_memory_freshness(
    metadata: Dict[str, Any],
    workspace_root: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Zero-LLM freshness check comparing stored symbol/file hashes against disk.
    Prefers symbol_hashes over whole-file hashes so unrelated edits in the same
    file do not cause false NEEDS_REVIEW warnings.
    """
    root = workspace_root or os.getcwd()
    symbol_hashes: Dict[str, str] = (metadata or {}).get("symbol_hashes") or {}
    file_hashes: Dict[str, str] = (metadata or {}).get("file_hashes") or {}

    if not symbol_hashes and not file_hashes:
        return {"freshness": "UNKNOWN", "changed": []}

    changed: List[str] = []
    checked = 0

    if symbol_hashes:
        for key, saved_sha in symbol_hashes.items():
            if "::" not in key:
                continue
            rel_f, sym = key.split("::", 1)
            abs_f = _resolve_candidate_path(rel_f, root)
            if not os.path.exists(abs_f):
                changed.append(f"{rel_f}::{sym} (file missing)")
                checked += 1
                continue
            cur_sha = compute_symbol_sha256(abs_f, sym)
            checked += 1
            if cur_sha is None:
                changed.append(f"{rel_f}::{sym} (symbol missing)")
            elif cur_sha != saved_sha:
                changed.append(f"{rel_f}::{sym}")
    else:
        for rel_f, saved_sha in file_hashes.items():
            abs_f = _resolve_candidate_path(rel_f, root)
            checked += 1
            if not os.path.exists(abs_f):
                changed.append(f"{rel_f} (missing)")
                continue
            cur_sha = ProvenanceTracker.compute_file_sha256(abs_f)
            if cur_sha and cur_sha != saved_sha:
                changed.append(rel_f)

    if checked == 0:
        return {"freshness": "UNKNOWN", "changed": []}
    return {
        "freshness": "NEEDS_REVIEW" if changed else "FRESH",
        "changed": changed,
    }


@dataclass
class FileActionRecord:
    """
    A single file modification provenance record.
    """
    id: str
    step_index: int
    file_path: str           # Relative or normalized path
    action: str              # "created" | "modified" | "deleted"
    file_hash_after: str     # SHA-256 hash after modification
    intent: str              # User intent or prompt that caused the change
    diff_summary: str        # Diff hunk if <= 20 lines, or semantic breadcrumb if > 20 lines
    lines_added: int = 0
    lines_removed: int = 0
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FileActionRecord":
        return cls(**data)


class ProvenanceTracker:
    """
    Tracks causal file provenance and performs disk reality checks.
    """
    def __init__(self, storage_path: Optional[str] = None):
        self.storage_path = storage_path
        self.records: List[FileActionRecord] = []
        self.file_latest_hash: Dict[str, str] = {}
        if self.storage_path and os.path.exists(self.storage_path):
            self._load()

    @staticmethod
    def compute_sha256(content: str) -> str:
        """Compute SHA-256 hash of a string, normalizing CRLF line endings to LF."""
        normalized = content.replace("\r\n", "\n").strip()
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def compute_file_sha256(abs_path: str) -> Optional[str]:
        """Compute SHA-256 hash of a file on disk, normalizing CRLF line endings to LF."""
        if not os.path.exists(abs_path) or os.path.isdir(abs_path):
            return None
        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            normalized = content.replace("\r\n", "\n").strip()
            return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
        except Exception:
            return None

    @classmethod
    def generate_diff_summary(cls, diff_text: str, max_lines: int = 20, is_raw_code: bool = False) -> Tuple[str, int, int]:
        """
        Processes a diff or raw code string.
        If diff is <= max_lines and has diff markers: returns exact unified diff hunk.
        If diff is > max_lines or raw code: extracts modified symbols and returns a high-signal Semantic Breadcrumb.
        Returns: (diff_summary, lines_added, lines_removed)
        """
        lines = diff_text.strip().split("\n")
        has_diff_markers = not is_raw_code and any(
            (l.startswith("+") and not l.startswith("+++")) or (l.startswith("-") and not l.startswith("---"))
            for l in lines
        )

        if has_diff_markers:
            added = sum(1 for l in lines if l.startswith("+") and not l.startswith("+++"))
            removed = sum(1 for l in lines if l.startswith("-") and not l.startswith("---"))
        else:
            added = len(lines)
            removed = 0

        if len(lines) <= max_lines and has_diff_markers:
            return diff_text.strip(), added, removed

        # Extract key symbols (functions, classes, variables, exports)
        symbol_pattern = re.compile(
            r'(?:def\s+|class\s+|function\s+|export\s+(?:default\s+)?(?:class|function|const|let|var|interface|type)\s+)([a-zA-Z0-9_]+)'
        )
        symbols = set()
        for line in lines:
            if not has_diff_markers or line.startswith("+") or line.startswith("-"):
                match = symbol_pattern.search(line)
                if match:
                    symbols.add(match.group(1))

        symbols_str = ", ".join(sorted(symbols)[:5]) if symbols else "general logic refactoring"

        if len(lines) <= max_lines and not has_diff_markers:
            return diff_text.strip(), added, removed

        label = "LARGE DIFF" if has_diff_markers else "FILE CONTENT"
        breadcrumb = (
            f"[{label}: +{added} lines, -{removed} lines across {len(lines)} total lines. "
            f"Key modified symbols: {{{symbols_str}}}. "
            f"Action: Read file directly on disk for complete AST & signature details.]"
        )
        return breadcrumb, added, removed

    def record_action(
        self,
        file_path: str,
        action: str,
        diff_text: str,
        intent: str,
        step_index: int,
        file_hash_after: Optional[str] = None
    ) -> FileActionRecord:
        """
        Record a file action with diff summary and SHA-256 hash.
        """
        is_raw = (action == "created")
        summary, added, removed = self.generate_diff_summary(diff_text, is_raw_code=is_raw)
        if not file_hash_after:
            file_hash_after = self.compute_sha256(diff_text)

        norm_path = file_path.replace("\\", "/")
        rec_id = f"{step_index}_{hash(norm_path) & 0xffffffff:x}"
        record = FileActionRecord(
            id=rec_id,
            step_index=step_index,
            file_path=norm_path,
            action=action,
            file_hash_after=file_hash_after,
            intent=intent,
            diff_summary=summary,
            lines_added=added,
            lines_removed=removed
        )
        self.records.append(record)
        self.file_latest_hash[norm_path] = file_hash_after
        self._save()
        return record

    def verify_freshness(self, workspace_root: str) -> Dict[str, Any]:
        """
        Performs an instant Disk Reality Check.
        Compares recorded SHA-256 hash against current disk state for each tracked file.
        Returns fresh vs stale file details.
        """
        stale_files = []
        fresh_files = []
        missing_files = []

        for norm_path, recorded_hash in self.file_latest_hash.items():
            abs_path = os.path.join(workspace_root, norm_path)
            if not os.path.exists(abs_path):
                missing_files.append({"file": norm_path, "recorded_hash": recorded_hash})
                continue

            current_hash = self.compute_file_sha256(abs_path)
            if current_hash != recorded_hash:
                stale_files.append({
                    "file": norm_path,
                    "recorded_hash": recorded_hash,
                    "current_hash": current_hash,
                    "warning": f"⚠️ STALE: '{norm_path}' was modified on disk since last recorded step."
                })
            else:
                fresh_files.append({"file": norm_path, "hash": current_hash})

        return {
            "all_fresh": len(stale_files) == 0 and len(missing_files) == 0,
            "stale_count": len(stale_files),
            "stale_files": stale_files,
            "fresh_count": len(fresh_files),
            "fresh_files": fresh_files,
            "missing_files": missing_files
        }

    def format_tier2_freshness(self, workspace_root: str) -> str:
        """
        Format the Tier 2 Disk Reality Check into a concise markdown section (< 100 tokens).
        """
        res = self.verify_freshness(workspace_root)
        lines = ["## 🛡️ Tier 2: Disk Reality Check (Freshness Verification)"]
        if res["all_fresh"]:
            lines.append(f"✅ All {res['fresh_count']} active workspace files match recorded memory hashes.")
        else:
            if res["stale_files"]:
                for s in res["stale_files"]:
                    lines.append(f"- {s['warning']} Inspect disk before editing.")
            if res["missing_files"]:
                for m in res["missing_files"]:
                    lines.append(f"- ⚠️ MISSING: '{m['file']}' recorded in memory was deleted from disk.")

        return "\n".join(lines) + "\n"

    def format_tier1_provenance(self, last_n_steps: int = 3) -> str:
        """
        Format the Tier 1 Causal File Provenance into a concise chronological ledger (< 250 tokens).
        """
        if not self.records:
            return "## ⚡ Tier 1: Causal File Provenance\nNo recent file modifications recorded.\n"

        recent = sorted(self.records, key=lambda r: r.step_index)[-last_n_steps:]
        lines = ["## ⚡ Tier 1: Causal File Provenance (Recent Action Timeline)"]
        for r in recent:
            lines.append(f"- Step {r.step_index} | `{r.file_path}` [{r.action.upper()}] (SHA: {r.file_hash_after})")
            lines.append(f"  Intent: \"{r.intent}\"")
            if r.diff_summary.startswith("[LARGE DIFF"):
                lines.append(f"  {r.diff_summary}")
            else:
                diff_indent = "\n    ".join(r.diff_summary.split("\n")[:6])
                lines.append(f"  Diff:\n    {diff_indent}")

        return "\n".join(lines) + "\n"

    def _save(self):
        if not self.storage_path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.storage_path)), exist_ok=True)
        data = {
            "records": [r.to_dict() for r in self.records],
            "file_latest_hash": self.file_latest_hash
        }
        with open(self.storage_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    def _load(self):
        if not self.storage_path or not os.path.exists(self.storage_path):
            return
        try:
            with open(self.storage_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.records = [FileActionRecord.from_dict(r) for r in data.get("records", [])]
            self.file_latest_hash = data.get("file_latest_hash", {})
        except Exception:
            self.records = []
            self.file_latest_hash = {}
