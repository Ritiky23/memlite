"""Zero-LLM deterministic repository checker for shared `.memlite/rules.json` invariants."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Pattern, Sequence, Tuple

STOP_TERMS = {
    "this", "that", "these", "those", "them", "then", "here", "there",
    "code", "file", "files", "data", "text", "line", "lines", "function",
    "method", "class", "any", "all", "the", "and", "for", "with", "from",
    "never", "avoid", "don", "dont", "not", "use", "using", "raw", "old",
}

# Mirrors memlite-extension/src/invariantDiagnostics.ts
KNOWN_ALIASES: Dict[str, List[str]] = {
    "pytorch": ["pytorch", "torch"],
    "tensorflow": ["tensorflow", "tf"],
    "javascript": ["javascript"],
    "typescript": ["typescript"],
    "lodash": ["lodash"],
    "axios": ["axios"],
    "moment": ["moment"],
    "jquery": ["jquery", r"\$\("],
    "console": [r"console\.log"],
    "print": [r"\bprint\("],
}

DEFAULT_IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "dist",
    "build",
    "out",
    ".next",
    ".mypy_cache",
    ".ruff_cache",
}

DEFAULT_SKIPPED_FILES = {
    "memlite_db.json",
    "invariants.json",
    "rules.json",
    "changelog.md",
}

CODE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".hpp",
    ".cs", ".rb", ".php", ".swift", ".sh", ".ps1", ".sql", ".yaml", ".yml",
}

IGNORE_RE = re.compile(r"memlite-ignore\b", re.IGNORECASE)
FORBIDDEN_TERM_RE = re.compile(
    r"\b(?:never\s+use|do\s+not\s+use|don'?t\s+use|avoid\s+using|avoid|forbidden\s*:|banned\s*:|ban)\s+`?([a-zA-Z0-9_.\-/]+)`?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RepoRule:
    id: str
    content: str
    rule_type: str
    regex: Pattern[str]
    explicit_pattern: bool
    files: Tuple[str, ...]
    exclude: Tuple[str, ...]
    severity: str


@dataclass(frozen=True)
class Violation:
    rule_id: str
    severity: str
    rule_type: str
    message: str
    file: str
    line: int
    column: int
    match: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _is_comment_line(trimmed: str) -> bool:
    return (
        trimmed.startswith("//")
        or trimmed.startswith("#")
        or trimmed.startswith("/*")
        or trimmed.startswith("*")
        or trimmed.startswith('"""')
        or trimmed.startswith("'''")
    )


def _infer_forbidden_term(content: str) -> Optional[str]:
    match = FORBIDDEN_TERM_RE.search(content)
    if not match or not match.group(1):
        return None
    term = match.group(1).rstrip(".,;:!?)'\"").strip().lower()
    if len(term) < 3 or term in STOP_TERMS:
        return None
    return term


def _normalize_globs(value: Any) -> Tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        return (value.replace("\\", "/"),)
    if isinstance(value, Sequence):
        return tuple(str(v).replace("\\", "/") for v in value if str(v).strip())
    return ()


def _matches_any_glob(rel_path: str, globs: Tuple[str, ...]) -> bool:
    norm = rel_path.replace("\\", "/")
    base = os.path.basename(norm)
    for pattern in globs:
        if fnmatch.fnmatch(norm, pattern) or fnmatch.fnmatch(base, pattern):
            return True
        # Allow "src/**/*.ts" to also match "src/app.ts" when fnmatch sees "**/"
        if "**/" in pattern and fnmatch.fnmatch(norm, pattern.replace("**/", "")):
            return True
    return False


def compile_rule(raw: Dict[str, Any], index: int = 0) -> Optional[RepoRule]:
    """Compile a single rule dict from `.memlite/rules.json`."""
    status = str(raw.get("status", "ACTIVE")).upper()
    if status != "ACTIVE":
        return None

    rule_type = str(raw.get("rule_type") or raw.get("ruleType") or "NEGATIVE_CONSTRAINT").upper()
    if rule_type != "NEGATIVE_CONSTRAINT":
        return None

    content = str(raw.get("content", "")).strip()
    if not content:
        return None

    rule_id = str(raw.get("id") or f"rule-{index + 1}").strip()
    severity = str(raw.get("severity", "error")).lower()
    if severity not in ("error", "warning"):
        severity = "error"

    raw_pattern = str(raw.get("pattern") or "").strip()
    if raw_pattern:
        try:
            compiled = re.compile(raw_pattern, re.IGNORECASE)
        except re.error:
            compiled = re.compile(re.escape(raw_pattern), re.IGNORECASE)
        explicit_pattern = True
    else:
        term = _infer_forbidden_term(content)
        if not term:
            return None
        aliases = KNOWN_ALIASES.get(term)
        source = rf"\b(?:{'|'.join(aliases)})\b" if aliases else rf"\b{re.escape(term)}\b"
        compiled = re.compile(source, re.IGNORECASE)
        explicit_pattern = False

    return RepoRule(
        id=rule_id,
        content=content,
        rule_type=rule_type,
        regex=compiled,
        explicit_pattern=explicit_pattern,
        files=_normalize_globs(raw.get("files") or raw.get("scope")),
        exclude=_normalize_globs(raw.get("exclude")),
        severity=severity,
    )


def load_rules(rules_path: str | Path) -> List[RepoRule]:
    """Load and compile active rules from a JSON rules file."""
    path = Path(rules_path)
    if not path.is_file():
        raise FileNotFoundError(f"Rules file not found: {path}")

    with path.open("r", encoding="utf-8-sig") as fh:
        data = json.load(fh)

    if isinstance(data, list):
        raw_rules = data
    elif isinstance(data, dict) and isinstance(data.get("rules"), list):
        raw_rules = data["rules"]
    else:
        raise ValueError(f"Invalid rules format in {path}: expected a JSON object with a 'rules' list.")

    compiled: List[RepoRule] = []
    for idx, entry in enumerate(raw_rules):
        if isinstance(entry, dict):
            rule = compile_rule(entry, index=idx)
            if rule is not None:
                compiled.append(rule)
    return compiled


def _iter_repo_files(root: Path) -> List[Path]:
    files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in DEFAULT_IGNORED_DIRS]
        for filename in sorted(filenames):
            if filename.lower() in DEFAULT_SKIPPED_FILES:
                continue
            p = Path(dirpath) / filename
            if p.suffix.lower() not in CODE_EXTENSIONS:
                continue
            files.append(p)
    return files


def _get_changed_files(root: Path, base_ref: Optional[str] = None) -> set[str]:
    """Return normalized POSIX relative paths of modified/untracked files in a git repo."""
    changed: set[str] = set()

    if base_ref:
        diff_proc = subprocess.run(
            ["git", "-C", str(root), "diff", "--name-only", f"{base_ref}...HEAD"],
            capture_output=True,
            text=True,
        )
        if diff_proc.returncode != 0:
            raise ValueError(diff_proc.stderr.strip() or f"Failed to diff against '{base_ref}'.")
        for line in diff_proc.stdout.splitlines():
            clean = line.strip().replace("\\", "/")
            if clean:
                changed.add(clean)

    status_proc = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"],
        capture_output=True,
        text=True,
    )
    if status_proc.returncode != 0:
        raise ValueError(status_proc.stderr.strip() or f"Not a git repository: {root}")

    for line in status_proc.stdout.splitlines():
        if len(line) < 4:
            continue
        entry = line[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1]
        entry = entry.strip('"').replace("\\", "/")
        if entry:
            changed.add(entry)

    return changed


def check_repository(
    root_path: str | Path = ".",
    rules_path: str | Path | None = None,
    rules: Optional[Sequence[RepoRule]] = None,
    max_file_bytes: int = 1_000_000,
    max_lines: int = 5000,
    changed_only: bool = False,
    base_ref: Optional[str] = None,
) -> List[Violation]:
    """Scan code files under root_path against compiled MemLite invariants."""
    root = Path(root_path).resolve()
    if rules is None:
        target_rules = Path(rules_path) if rules_path else (root / ".memlite" / "rules.json")
        if not target_rules.is_absolute():
            # Allow passing relative to cwd or relative to root
            if not target_rules.is_file() and (root / target_rules).is_file():
                target_rules = root / target_rules
        active_rules = load_rules(target_rules)
    else:
        active_rules = list(rules)

    if not active_rules:
        return []

    changed_filter: Optional[set[str]] = None
    if changed_only or base_ref:
        changed_filter = _get_changed_files(root, base_ref=base_ref)
        if not changed_filter:
            return []

    violations: List[Violation] = []
    for file_path in _iter_repo_files(root):
        rel_path = file_path.relative_to(root).as_posix()
        if changed_filter is not None and rel_path not in changed_filter:
            continue
        try:
            if file_path.stat().st_size > max_file_bytes:
                continue
            text = file_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        applicable = [
            r for r in active_rules
            if (not r.files or _matches_any_glob(rel_path, r.files))
            and (not r.exclude or not _matches_any_glob(rel_path, r.exclude))
        ]
        if not applicable:
            continue

        lines = text.splitlines()
        if len(lines) > max_lines:
            continue

        prev_ignored = False
        for line_idx, line_text in enumerate(lines, start=1):
            trimmed = line_text.strip()
            current_ignored = bool(IGNORE_RE.search(line_text))
            if not trimmed or current_ignored or prev_ignored:
                prev_ignored = current_ignored
                continue

            is_comment = _is_comment_line(trimmed)
            for rule in applicable:
                if is_comment and not rule.explicit_pattern:
                    continue
                for match in rule.regex.finditer(line_text):
                    violations.append(
                        Violation(
                            rule_id=rule.id,
                            severity=rule.severity,
                            rule_type=rule.rule_type,
                            message=rule.content,
                            file=rel_path,
                            line=line_idx,
                            column=match.start() + 1,
                            match=match.group(0),
                        )
                    )
            prev_ignored = current_ignored

    return violations


def format_text(violations: Sequence[Violation]) -> str:
    if not violations:
        return "MemLite check passed: 0 violations found."

    lines = [
        f"{v.file}:{v.line}:{v.column} [{v.severity}] {v.rule_id}: {v.message} (matched '{v.match}')"
        for v in violations
    ]
    errors = sum(1 for v in violations if v.severity == "error")
    warnings = sum(1 for v in violations if v.severity == "warning")
    lines.append(f"\nFound {errors} error(s), {warnings} warning(s).")
    return "\n".join(lines)


def format_json(violations: Sequence[Violation]) -> str:
    errors = sum(1 for v in violations if v.severity == "error")
    warnings = sum(1 for v in violations if v.severity == "warning")
    payload = {
        "ok": errors == 0,
        "errors": errors,
        "warnings": warnings,
        "violations": [v.to_dict() for v in violations],
    }
    return json.dumps(payload, indent=2)
