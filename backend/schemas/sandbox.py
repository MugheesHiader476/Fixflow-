"""Code changes, sandbox test runs and the narrow contract between the backend and the sandbox runner.

Agents propose file contents and ask for a test run. They never choose the command: the owner sets each
repository's setup and test commands. The runner container holds no database or provider credentials.
"""

import re
from datetime import datetime
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator

from backend.schemas.pipeline import Contract
from backend.security.policy import validate_text

SAFE_PATH = re.compile(r"^(?!/)(?!.*(^|/)\.\.(/|$))(?!\.git(/|$))[A-Za-z0-9._@+\-/ ]{1,300}$")
TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec)(/|$)|(^|/)(test_[^/]+|[^/]+_test\.[a-z]+|[^/]+\.(test|spec)\.[a-z]+)$"
)


def valid_path(value: str) -> str:
    value = value.strip()
    if not SAFE_PATH.fullmatch(value) or "//" in value or value.endswith("/"):
        raise ValueError("Use a repository-relative file path without .. or .git")
    return value


def is_test_path(value: str) -> bool:
    return bool(TEST_PATH.search(value))


class SandboxConfig(Contract):
    """The sandbox runner is off until a runner token is set on both the backend and the runner container."""

    runner_token: SecretStr | None = None
    job_timeout_seconds: int = Field(default=600, ge=30, le=3600)
    max_output_chars: int = Field(default=12000, ge=1000, le=200000)
    max_patch_files: int = Field(default=20, ge=1, le=200)
    max_patch_bytes: int = Field(default=400_000, ge=1000, le=5_000_000)
    build_runs_per_item: int = Field(default=3, ge=1, le=20)
    check_runs_per_item: int = Field(default=3, ge=1, le=20)
    # Start the reviewer, then the QA engineer, on their own after a tester finishes with passing tests.
    auto_checks: bool = True

    @field_validator("runner_token", mode="before")
    @classmethod
    def optional_token(cls, value: object) -> object:
        return None if value == "" else value

    @property
    def enabled(self) -> bool:
        return self.runner_token is not None and len(self.runner_token.get_secret_value()) >= 32


class PatchFile(Contract):
    path: str = Field(min_length=1, max_length=300)
    content: str | None = Field(default=None, max_length=400_000, description="New full file content; null deletes")

    @field_validator("path")
    @classmethod
    def safe(cls, value: str) -> str:
        return valid_path(value)


class ProposePatch(Contract):
    """Developer/tester tool: set full contents for files in the work item's change (later calls add or replace)."""

    files: list[PatchFile] = Field(min_length=1, max_length=20)
    summary: str = Field(min_length=1, max_length=2000, description="What this change does and why, in your words")

    @field_validator("summary")
    @classmethod
    def valid_summary(cls, value: str) -> str:
        return validate_text(value, maximum=2000)

    @model_validator(mode="after")
    def unique_paths(self) -> "ProposePatch":
        if len({item.path for item in self.files}) != len(self.files):
            raise ValueError("List each file once")
        return self


class RunTests(Contract):
    """Developer/tester tool: run the owner's test command on the change in the sandbox."""

    reason: str = Field(default="", max_length=300, description="What you expect this run to show")


class RepoSettings(Contract):
    setup_command: str = Field(default="", max_length=500, description="For example: pip install -r requirements.txt")
    test_command: str = Field(min_length=1, max_length=500, description="For example: pytest -q")
    qa_command: str = Field(default="", max_length=500, description="For example: npx playwright test")

    @field_validator("setup_command", "test_command", "qa_command")
    @classmethod
    def one_line(cls, value: str) -> str:
        value = value.strip()
        if any(character in value for character in "\r\n\x00"):
            raise ValueError("Use a single-line command")
        return value


class SandboxRepoView(Contract):
    account_id: UUID
    resource_id: str
    name: str
    setup_command: str | None
    test_command: str | None
    qa_command: str | None = None


class BuildRequest(Contract):
    account_id: UUID
    resource_id: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("note")
    @classmethod
    def valid_note(cls, value: str | None) -> str | None:
        return validate_text(value, maximum=500) if value and value.strip() else None


class ReadChange(Contract):
    """Reviewer/QA tool: the change under review: files, diff, last test run and the item's acceptance criteria."""


class RunQa(Contract):
    """QA tool: run the owner's QA command (for example a Playwright suite) on the change in the sandbox."""

    reason: str = Field(default="", max_length=300, description="Which acceptance criteria this run checks")


class Finding(Contract):
    path: str = Field(default="", max_length=300, description="File the finding is about, if any")
    severity: str = Field(pattern=r"^(blocker|major|minor)$")
    comment: str = Field(min_length=1, max_length=1000)

    @field_validator("comment")
    @classmethod
    def valid_comment(cls, value: str) -> str:
        return validate_text(value, maximum=1000)


class SubmitReview(Contract):
    """Reviewer tool: record the review of the current change version. Approve only with no blocker findings."""

    verdict: str = Field(pattern=r"^(approve|request_changes)$")
    summary: str = Field(min_length=1, max_length=2000)
    findings: list[Finding] = Field(default_factory=list, max_length=20)

    @field_validator("summary")
    @classmethod
    def valid_summary(cls, value: str) -> str:
        return validate_text(value, maximum=2000)

    @model_validator(mode="after")
    def no_blocker_approval(self) -> "SubmitReview":
        if self.verdict == "approve" and any(item.severity == "blocker" for item in self.findings):
            raise ValueError("A review with a blocker finding must request changes")
        return self


class CriterionResult(Contract):
    criterion: str = Field(min_length=1, max_length=500)
    status: str = Field(pattern=r"^(met|not_met|unverified)$")
    evidence: str = Field(default="", max_length=1000, description="What you observed that shows the status")

    @field_validator("criterion", "evidence")
    @classmethod
    def valid_text(cls, value: str) -> str:
        return validate_text(value, maximum=1000) if value else value


class SubmitQaReport(Contract):
    """QA tool: report each acceptance criterion as met, not met or unverified. Pass only if every one is met."""

    verdict: str = Field(pattern=r"^(pass|fail)$")
    summary: str = Field(min_length=1, max_length=2000)
    criteria: list[CriterionResult] = Field(min_length=1, max_length=20)

    @field_validator("summary")
    @classmethod
    def valid_summary(cls, value: str) -> str:
        return validate_text(value, maximum=2000)

    @model_validator(mode="after")
    def pass_needs_every_criterion(self) -> "SubmitQaReport":
        if self.verdict == "pass" and any(item.status != "met" for item in self.criteria):
            raise ValueError("Report fail unless every acceptance criterion is met")
        return self


class ChangeCheckView(Contract):
    kind: str
    verdict: str
    summary: str
    findings: list[dict[str, object]]
    stale: bool = Field(description="The change was edited after this check")
    created_at: datetime


class RunReport(Contract):
    status: str
    exit_code: int | None
    output: str
    finished_at: datetime | None


class CodeChangeView(Contract):
    id: UUID
    repository: str
    base_branch: str
    base_sha: str
    summary: str
    files: list[str]
    status: str
    last_test: RunReport | None
    updated_at: datetime
    checks: list[ChangeCheckView] = Field(default_factory=list)


# Runner <-> backend contract (internal API, authenticated with the runner token).


class RunnerFile(Contract):
    path: str
    content: str | None


class ClaimedJob(Contract):
    job_id: UUID
    clone_url: str
    token: SecretStr
    base_sha: str
    files: list[RunnerFile]
    setup_command: str
    test_command: str
    timeout_seconds: int
    max_output_chars: int


class JobResult(Contract):
    exit_code: int | None = Field(default=None, ge=-1000, le=1000)
    status: str = Field(pattern=r"^(passed|failed|error|timeout)$")
    output: str = Field(default="", max_length=200_000)
    diff: str = Field(default="", max_length=2_000_000)
