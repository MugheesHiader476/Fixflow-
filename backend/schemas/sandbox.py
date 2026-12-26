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

    @field_validator("setup_command", "test_command")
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


class BuildRequest(Contract):
    account_id: UUID
    resource_id: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("note")
    @classmethod
    def valid_note(cls, value: str | None) -> str | None:
        return validate_text(value, maximum=500) if value and value.strip() else None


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
