"""Owner-scoped bounded workspace workflows; model tool arguments grant no permissions."""

import re
from datetime import date, datetime
from email.utils import parseaddr
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator

from backend.schemas.connectors import Provider
from backend.schemas.pipeline import Contract
from backend.security.policy import validate_text


def email_address(value: str) -> str:
    if any(character in value for character in "\r\n\x00") or len(value) > 254:
        raise ValueError("Invalid email address")
    name, address = parseaddr(value, strict=True)
    if name or address != value.strip() or address.count("@") != 1 or any(c.isspace() for c in address):
        raise ValueError("Use one exact email address")
    local, domain = address.rsplit("@", 1)
    if not local or "." not in domain or not address.isascii():
        raise ValueError("Invalid email address")
    return local + "@" + domain.lower()


class GrokConfig(Contract):
    """Chat model for the workspace assistant: Groq (Chat Completions, default) or xAI Grok (Responses API).

    Defaults fit Groq's free tier for qwen/qwen3.8-27b (measured 2026-12-11: 8,000 tokens/minute, 1,000
    requests/day): one step sends at most 6,000 input + 900 output tokens. Raise them only on a paid plan.
    """

    provider: Literal["xai", "groq"] = "groq"
    api_key: SecretStr | None = None
    model: str | None = Field(default=None, max_length=100, pattern=r"^[a-zA-Z0-9._-]+(/[a-zA-Z0-9._-]+)?$")
    reasoning_effort: Literal["low", "medium", "high"] | None = "low"
    timeout_seconds: float = Field(default=60, ge=1, le=60)
    max_steps: int = Field(default=12, ge=2, le=20)
    max_output_tokens: int = Field(default=900, ge=300, le=4000)
    input_token_limit: int = Field(default=6000, ge=2000, le=32000)
    requests_per_minute: int = Field(default=20, ge=1, le=60)
    run_timeout_seconds: int = Field(default=900, ge=60, le=1800)

    @field_validator("api_key", "model", "reasoning_effort", mode="before")
    @classmethod
    def optional_value(cls, value: object) -> object:
        return None if value == "" else value

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.model)


MODEL_NAME = re.compile(r"^[a-zA-Z0-9._:-]+(/[a-zA-Z0-9._:-]+)?$")
ROUTABLE_ROLES = frozenset(
    {"assistant", "pm", "researcher", "communicator", "developer", "tester", "reviewer", "qa", "release"}
)


class AgentModelsConfig(Contract):
    """Optional per-role model routing. Unset roles use GROK__MODEL on GROK__PROVIDER.

    `role_models` picks another model on the same provider for a role (for example a small model for triage).
    `local_roles` sends those roles to an OpenAI-compatible server instead, such as Ollama, llama.cpp or vLLM on
    a machine you control, so their workspace content never reaches the cloud provider.
    """

    role_models: dict[str, str] = Field(default_factory=dict)
    local_base_url: str | None = Field(default=None, max_length=300)
    local_model: str | None = Field(default=None, max_length=100)
    local_api_key: SecretStr | None = None
    local_roles: list[str] = Field(default_factory=list, max_length=9)

    @field_validator("local_base_url", "local_model", "local_api_key", mode="before")
    @classmethod
    def optional_value(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("role_models")
    @classmethod
    def known_role_models(cls, value: dict[str, str]) -> dict[str, str]:
        for role, model in value.items():
            if role not in ROUTABLE_ROLES or not MODEL_NAME.fullmatch(model) or len(model) > 100:
                raise ValueError("Use known agent roles and plain model names in AGENT_MODELS__ROLE_MODELS")
        return value

    @field_validator("local_roles")
    @classmethod
    def known_local_roles(cls, value: list[str]) -> list[str]:
        if not set(value) <= ROUTABLE_ROLES:
            raise ValueError("AGENT_MODELS__LOCAL_ROLES lists an unknown agent role")
        return value

    @field_validator("local_base_url")
    @classmethod
    def plain_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            raise ValueError("AGENT_MODELS__LOCAL_BASE_URL must be an http(s) address without credentials")
        if parts.query or parts.fragment:
            raise ValueError("AGENT_MODELS__LOCAL_BASE_URL must not have a query or fragment")
        return value.rstrip("/")

    @field_validator("local_model")
    @classmethod
    def plain_model(cls, value: str | None) -> str | None:
        if value is not None and not MODEL_NAME.fullmatch(value):
            raise ValueError("AGENT_MODELS__LOCAL_MODEL must be a plain model name")
        return value

    @model_validator(mode="after")
    def local_route_complete(self) -> "AgentModelsConfig":
        if self.local_roles and (self.local_base_url is None or self.local_model is None):
            raise ValueError("Set AGENT_MODELS__LOCAL_BASE_URL and AGENT_MODELS__LOCAL_MODEL for local roles")
        return self


class RunRequest(Contract):
    question: str = Field(min_length=1, max_length=4000)
    project: str | None = Field(default=None, min_length=1, max_length=100)
    account_ids: list[UUID] = Field(default_factory=list, max_length=20)
    parent_run_id: UUID | None = None
    include_connections: bool = True
    action_mode: Literal["draft", "auto"] = "draft"
    allow_email_actions: bool = False
    allowed_recipients: list[str] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def validate_request(self) -> "RunRequest":
        self.question = validate_text(self.question)
        if self.project is not None:
            self.project = validate_text(self.project, maximum=100)
        self.allowed_recipients = list(dict.fromkeys(email_address(value) for value in self.allowed_recipients))
        if self.action_mode == "auto" and not self.allowed_recipients:
            raise ValueError("Automatic sending requires exact authorized recipient addresses")
        return self

    @property
    def email_enabled(self) -> bool:
        return self.allow_email_actions or self.action_mode == "auto"


class ChatRequest(Contract):
    question: str = Field(min_length=1, max_length=4000)
    parent_message_id: UUID | None = None

    @field_validator("question")
    @classmethod
    def valid_question(cls, value: str) -> str:
        return validate_text(value)


class ToolArgs(Contract):
    account_id: UUID


class SearchSnapshots(Contract):
    query: str = Field(min_length=1, max_length=500)
    provider: Provider | None = None
    after: date | None = Field(
        default=None, description="Only sources sent, posted or changed on or after this date (YYYY-MM-DD)"
    )
    before: date | None = Field(
        default=None, description="Only sources sent, posted or changed on or before this date (YYYY-MM-DD)"
    )


class SearchProvider(ToolArgs):
    query: str = Field(default="", max_length=300)
    resource_id: str | None = Field(default=None, max_length=2048)
    cursor: str | None = Field(default=None, max_length=4096)
    limit: int = Field(default=5, ge=1, le=10)


class ReadProvider(ToolArgs):
    resource_id: str = Field(min_length=1, max_length=2048)
    path: str | None = Field(default=None, max_length=1000)
    revision: str | None = Field(default=None, max_length=100)


class PrepareFile(ReadProvider):
    format: Literal["original", "pdf"] = "original"


class DraftEmail(ToolArgs):
    recipient: str = Field(max_length=254)
    subject: str = Field(min_length=1, max_length=200, pattern=r"^[^\r\n\x00]+$")
    body: str = Field(min_length=1, max_length=12000)
    reply_message_id: str | None = Field(default=None, max_length=200, pattern=r"^[a-zA-Z0-9_-]+$")
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("recipient")
    @classmethod
    def valid_email(cls, value: str) -> str:
        return email_address(value)


class DraftSlackMessage(ToolArgs):
    channel_id: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,100}$", description="A selected Slack channel ID")
    text: str = Field(min_length=1, max_length=4000)
    thread_ts: str | None = Field(
        default=None, pattern=r"^\d{1,12}\.\d{1,9}$", description="Reply in this thread (its first message ts)"
    )
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("text")
    @classmethod
    def valid_text(cls, value: str) -> str:
        return validate_text(value, maximum=4000)


class DraftGitHubComment(ToolArgs):
    resource_id: str = Field(min_length=1, max_length=100, description="Selected repository numeric ID")
    issue_number: int = Field(ge=1, le=10_000_000, description="Issue or pull request number")
    body: str = Field(min_length=1, max_length=8000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("body")
    @classmethod
    def valid_body(cls, value: str) -> str:
        return validate_text(value, maximum=8000)


class DraftGitHubRelease(ToolArgs):
    resource_id: str = Field(min_length=1, max_length=100, description="Selected repository numeric ID")
    tag_name: str = Field(
        min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$", description="For example v1.4.0"
    )
    name: str = Field(min_length=1, max_length=200, description="Release title")
    body: str = Field(min_length=1, max_length=8000, description="Release notes in Markdown")
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("name", "body")
    @classmethod
    def valid_text(cls, value: str) -> str:
        return validate_text(value, maximum=8000)

    @field_validator("tag_name")
    @classmethod
    def safe_tag(cls, value: str) -> str:
        if ".." in value or value.endswith((".", "/", ".lock")) or "//" in value:
            raise ValueError("Use a plain tag name such as v1.4.0")
        return value


class DraftDriveDocument(ToolArgs):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20000, description="Document text; Markdown headings are kept")
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("title")
    @classmethod
    def valid_title(cls, value: str) -> str:
        return validate_text(value, maximum=200)

    @field_validator("body")
    @classmethod
    def valid_body(cls, value: str) -> str:
        return validate_text(value, maximum=20000)


class Material(Contract):
    id: str
    title: str
    text: str = Field(max_length=12000)
    reference: dict[str, object]
    observed_at: datetime
    warning: str | None = None


class AgentCitation(Contract):
    evidence_id: str
    quote: str = Field(min_length=1, max_length=1200)


class AgentClaim(Contract):
    text: str = Field(min_length=1, max_length=2000)
    citations: list[AgentCitation] = Field(min_length=1, max_length=8)


class Finish(Contract):
    answer: str = Field(
        min_length=1,
        max_length=12000,
        description=(
            "One or two full sentences that directly answer the question, never a title or topic. Example: "
            "'The release is blocked by failing integration tests; Sara owns it.'"
        ),
    )
    claims: list[AgentClaim] = Field(
        default_factory=list, max_length=12, description="Factual claims, each with exact-quote citations."
    )
    limitations: list[str] = Field(default_factory=list, max_length=10, description="Missing or uncertain evidence.")


class ActionApproval(Contract):
    expected_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class ActionView(Contract):
    id: UUID
    account_id: UUID
    kind: str = "email"
    status: str
    payload: dict[str, object]
    payload_hash: str
    provider_message_id: str | None
    error: str | None


class FileView(Contract):
    id: UUID
    filename: str
    mime_type: str
    download_path: str


class RunView(Contract):
    id: UUID
    question: str
    status: str
    answer: Finish | None
    materials: list[Material]
    actions: list[ActionView]
    files: list[FileView]
    steps: int
    usage: dict[str, int | None]
    error: str | None
    created_at: datetime
    parent_run_id: UUID | None = None
