"""Optional export of agent step traces as OpenTelemetry spans (OTLP over HTTP, JSON encoding)."""

from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator

from backend.schemas.pipeline import Contract


class TracingConfig(Contract):
    # Base URL of an OTLP/HTTP collector, for example http://jaeger:4318 (Compose "tracing" profile) or a
    # self-hosted Langfuse at https://langfuse.example/api/public/otel. Empty keeps traces in FixFlow only.
    otlp_endpoint: str = ""
    # Extra header for the collector, as "Name=value" (Langfuse: "Authorization=Basic <base64 key pair>").
    otlp_header: SecretStr | None = None
    service_name: str = Field(default="fixflow", min_length=1, max_length=60)
    timeout_seconds: float = Field(default=5.0, ge=0.5, le=30)

    @field_validator("otlp_endpoint")
    @classmethod
    def http_endpoint(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return ""
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.query:
            raise ValueError("TRACING__OTLP_ENDPOINT must be an http(s) URL without credentials or a query")
        return value

    @field_validator("otlp_header", mode="before")
    @classmethod
    def optional_header(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("otlp_header")
    @classmethod
    def name_value(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            name, separator, header = value.get_secret_value().partition("=")
            if not separator or not name.strip() or not header.strip() or "\n" in header or "\r" in header:
                raise ValueError("TRACING__OTLP_HEADER must look like Name=value")
        return value
