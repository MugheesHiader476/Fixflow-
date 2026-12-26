import json
import os
import sys
from datetime import date
from pathlib import Path

import pytest

from scripts.evaluate import ROOT, audit_ignores, main, run_gate, save_report


def test_failed_command_is_not_reported_as_pass(tmp_path: Path) -> None:
    result = run_gate("intentional-failure", [sys.executable, "-c", "raise SystemExit(7)"], tmp_path, dict(os.environ))
    assert result["status"] == "FAIL" and result["exit_code"] == 7
    save_report(tmp_path, [result])
    assert json.loads((tmp_path / "summary.json").read_text())["passed"] is False


def test_evaluation_rejects_application_database_before_running_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["evaluate", "--output", str(ROOT / ".local/evaluation-guard")])
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://example@localhost/application")
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2


def write_exceptions(path: Path, review_by: str, version: str = "1.0.0") -> Path:
    exceptions = path / "exceptions.json"
    exceptions.write_text(json.dumps({"exceptions": [
        {"id": "CVE-0000-1", "package": "Example", "version": version, "reason": "test", "review_by": review_by}
    ]}))
    return exceptions


def test_audit_exception_applies_only_in_date_and_to_the_locked_version(tmp_path: Path) -> None:
    lock = tmp_path / "lock.txt"
    lock.write_text("example==1.0.0 \\\n    --hash=sha256:abc\n")
    today = date(2027, 1, 1)
    assert audit_ignores(today, write_exceptions(tmp_path, "2027-01-31"), lock) == ["--ignore-vuln", "CVE-0000-1"]
    assert audit_ignores(today, write_exceptions(tmp_path, "2026-12-31"), lock) == []
    assert audit_ignores(today, write_exceptions(tmp_path, "2027-01-31", "1.0.1"), lock) == []


def test_shipped_audit_exceptions_are_reviewed_and_short_lived() -> None:
    entries = json.loads((ROOT / "scripts/audit_exceptions.json").read_text())["exceptions"]
    for entry in entries:
        assert entry["reason"] and entry["package"] and entry["version"]
        # An exception is a reviewed, temporary decision, never a permanent mute.
        assert (date.fromisoformat(entry["review_by"]) - date(2026, 12, 26)).days <= 62
