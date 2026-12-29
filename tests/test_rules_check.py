import json
import subprocess
import sys
from pathlib import Path

from memlite.rules_check import check_repository, format_json, format_text, load_rules


def _write_rules(tmp_path: Path, rules: list) -> Path:
    rules_file = tmp_path / ".memlite" / "rules.json"
    rules_file.parent.mkdir(parents=True, exist_ok=True)
    rules_file.write_text(json.dumps({"version": 1, "rules": rules}), encoding="utf-8")
    return rules_file


def test_check_repository_inferred_alias_and_comment_skipping(tmp_path: Path):
    _write_rules(tmp_path, [
        {"id": "no-pytorch", "content": "Never use PyTorch", "severity": "error"},
    ])
    src = tmp_path / "src"
    src.mkdir()
    (src / "bad.py").write_text(
        "# Never mention torch in comment\nimport torch\n",
        encoding="utf-8",
    )

    violations = check_repository(tmp_path)
    assert len(violations) == 1
    assert violations[0].file == "src/bad.py"
    assert violations[0].line == 2
    assert violations[0].match == "torch"
    assert violations[0].rule_id == "no-pytorch"


def test_check_repository_respects_memlite_ignore(tmp_path: Path):
    _write_rules(tmp_path, [
        {"id": "no-axios", "content": "Never use axios", "severity": "error"},
    ])
    (tmp_path / "client.js").write_text(
        "import axios from 'axios'; // memlite-ignore\n"
        "// memlite-ignore\n"
        "const a = axios.get('/ok');\n"
        "const b = axios.get('/flagged');\n",
        encoding="utf-8",
    )

    violations = check_repository(tmp_path)
    assert len(violations) == 1
    assert violations[0].line == 4


def test_check_repository_files_glob_and_severity(tmp_path: Path):
    _write_rules(tmp_path, [
        {
            "id": "no-fetch",
            "content": "Use apiClient instead of fetch",
            "pattern": r"\bfetch\(",
            "files": ["src/**/*.ts"],
            "exclude": ["src/api/**"],
            "severity": "warning",
        },
    ])
    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "src" / "api" / "http.ts").write_text("export const req = () => fetch('/x');\n", encoding="utf-8")
    (tmp_path / "src" / "app.ts").write_text("fetch('/y');\n", encoding="utf-8")
    (tmp_path / "other.js").write_text("fetch('/z');\n", encoding="utf-8")

    violations = check_repository(tmp_path)
    assert len(violations) == 1
    assert violations[0].file == "src/app.ts"
    assert violations[0].severity == "warning"

    payload = json.loads(format_json(violations))
    assert payload["ok"] is True
    assert payload["errors"] == 0
    assert payload["warnings"] == 1
    assert "src/app.ts:1:1 [warning] no-fetch" in format_text(violations)


def test_skips_inactive_rules(tmp_path: Path):
    rules_file = _write_rules(tmp_path, [
        {"id": "old-rule", "content": "Never use lodash", "status": "REVOKED"},
    ])
    assert load_rules(rules_file) == []


def test_cli_check_exit_codes(tmp_path: Path):
    rules_file = _write_rules(tmp_path, [
        {"id": "no-axios", "content": "Never use axios", "severity": "error"},
    ])
    (tmp_path / "app.js").write_text("axios.get('/test');\n", encoding="utf-8")

    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "-m", "memlite.cli", "check", "--path", str(tmp_path), "--rules", str(rules_file), "--format", "json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["errors"] == 1


def test_check_repository_changed_only(tmp_path: Path):
    _write_rules(tmp_path, [
        {"id": "no-axios", "content": "Never use axios", "severity": "error"},
    ])
    old_file = tmp_path / "legacy.js"
    old_file.write_text("axios.get('/legacy');\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "add", "legacy.js", ".memlite/rules.json"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(tmp_path), check=True, capture_output=True)

    # New untouched violation in legacy.js should be skipped under --changed-only
    assert check_repository(tmp_path, changed_only=True) == []

    # A new/modified file with a violation IS caught
    new_file = tmp_path / "new.js"
    new_file.write_text("axios.get('/new');\n", encoding="utf-8")
    violations = check_repository(tmp_path, changed_only=True)
    assert len(violations) == 1
    assert violations[0].file == "new.js"
