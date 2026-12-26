"""Configuration has one source of truth: `backend/config.py`.

Every backend setting must be documented in both environment examples and passed by Docker Compose, with the same
default everywhere. Stale or misspelled variables fail here instead of being silently ignored (`extra="ignore"`).
"""

import json
import re
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, SecretStr, TypeAdapter

from backend.config import Settings

ROOT = Path(__file__).resolve().parents[2]
NESTED = (
    "pipeline",
    "connectors",
    "evidence",
    "embeddings",
    "grok",
    "agent_models",
    "security",
    "work_board",
    "sandbox",
    "tracing",
)

# Pipeline tuning beyond these operator-facing fields stays in the validated `PIPELINE` JSON object.
PIPELINE_EXPOSED = {
    "ocr_enabled",
    "ocr_language",
    "parser_timeout_seconds",
    "processing_timeout_seconds",
    "process_memory_mb",
    "cache_enabled",
}
# Variables read by the frontend, the compose file itself or the runtime-login provisioning, not by Settings.
NON_BACKEND = {
    "NEXT_PUBLIC_API_URL",
    "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY",
    "NEXT_PUBLIC_CLERK_SIGN_IN_URL",
    "NEXT_PUBLIC_CLERK_SIGN_UP_URL",
    "NEXT_PUBLIC_CLERK_SIGN_IN_FALLBACK_REDIRECT_URL",
    "NEXT_PUBLIC_CLERK_SIGN_UP_FALLBACK_REDIRECT_URL",
    "CLERK_SECRET_KEY",
    "POSTGRES_RUNTIME_USER",
    "POSTGRES_RUNTIME_PASSWORD",
}
# Docker fixes these to container-internal values; the native examples carry the host values.
COMPOSE_FIXED = {
    "POSTGRES_HOST": "db",
    "POSTGRES_PORT": "5432",
    "FIXFLOW_DATA_DIR": "/app/data",
    "EMBEDDINGS__URL": "http://ollama:11434",
}
# DATABASE_URL is the native alternative to POSTGRES_*; Compose always uses the discrete fields.
NOT_IN_COMPOSE = {"DATABASE_URL"}
# Only meaningful for native processes; the root example is Docker's.
NATIVE_ONLY = {"DATABASE_URL", "POSTGRES_HOST", "FIXFLOW_DATA_DIR"}
# Intentional differences between the code default and the shipped examples (opt-in or environment-specific).
EXAMPLE_OVERRIDES = {
    "EMBEDDINGS__URL": "Embeddings are opt-in; examples point at the project Ollama",
    "EMBEDDINGS__MODEL": "Embeddings are opt-in; there is no implicit model",
    "GROK__MODEL": "The chat model is an explicit operator choice",
    "PIPELINE__OCR_ENABLED": "OCR needs Tesseract/Poppler; the examples and Docker image provide them",
    "FIXFLOW_DATA_DIR": "Native data lives in the gitignored doc/ directory",
}


def settings_variables() -> dict[str, tuple[type[BaseModel], str]]:
    names: dict[str, tuple[type[BaseModel], str]] = {}
    for name in Settings.model_fields:
        if name in NESTED:
            model = Settings.model_fields[name].annotation
            assert isinstance(model, type) and issubclass(model, BaseModel)
            for field in model.model_fields:
                if name == "pipeline" and field not in PIPELINE_EXPOSED:
                    continue
                names[f"{name}__{field}".upper()] = (model, field)
            if name == "pipeline":
                names["PIPELINE"] = (Settings, name)
        else:
            names[name.upper()] = (Settings, name)
    return names


def example(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / path).read_text().splitlines():
        match = re.match(r"^#?\s*([A-Z][A-Z0-9_]*)=(.*)$", line)
        if match and (not line.startswith("#") or match[1] == "DATABASE_URL"):
            values[match[1]] = match[2]
    return values


def compose_environment() -> dict[str, str]:
    document = yaml.safe_load((ROOT / "compose.yaml").read_text())
    return {key: str(value) for key, value in document["x-backend-environment"].items()}


def compose_default(value: str) -> str | None:
    """Return the `${X:-default}` fallback; required `${X:?message}` secrets have none to compare."""
    match = re.fullmatch(r"\$\{([A-Z0-9_]+)(:?[-?])(.*)\}", value)
    if not match:
        return None
    return "" if "?" in match[2] else match[3]


def coerce(model: type[BaseModel], field: str, raw: str) -> object:
    info = model.model_fields[field]
    if raw == "" or ("SecretStr" in str(info.annotation) and raw != "[]"):
        return None
    text = raw.strip('"')
    adapter: TypeAdapter[object] = TypeAdapter(info.annotation or object)
    try:
        return adapter.validate_python(text)
    except ValueError:
        return adapter.validate_python(json.loads(text))


def default(model: type[BaseModel], field: str) -> object:
    value = model.model_fields[field].get_default(call_default_factory=True)
    return None if isinstance(value, SecretStr) else value


VARIABLES = settings_variables()
ROOT_EXAMPLE = example(".env.example")
BACKEND_EXAMPLE = example("backend/.env.example")
COMPOSE = compose_environment()


@pytest.mark.parametrize("name", sorted(VARIABLES))
def test_every_setting_is_documented_and_passed_to_docker(name: str) -> None:
    assert name in BACKEND_EXAMPLE, f"{name} missing from backend/.env.example"
    if name not in NATIVE_ONLY:
        assert name in ROOT_EXAMPLE, f"{name} missing from .env.example"
    if name not in NOT_IN_COMPOSE:
        assert name in COMPOSE, f"{name} missing from compose.yaml x-backend-environment"


@pytest.mark.parametrize(
    ("source", "names"),
    [(".env.example", ROOT_EXAMPLE), ("backend/.env.example", BACKEND_EXAMPLE), ("compose.yaml", COMPOSE)],
)
def test_no_stale_or_unknown_variables(source: str, names: dict[str, str]) -> None:
    unknown = sorted(set(names) - set(VARIABLES) - NON_BACKEND)
    assert not unknown, f"{source} has variables no setting reads: {unknown}"


@pytest.mark.parametrize("name", sorted(set(ROOT_EXAMPLE) & set(BACKEND_EXAMPLE) & set(VARIABLES)))
def test_examples_agree(name: str) -> None:
    model, field = VARIABLES[name]
    root, native = coerce(model, field, ROOT_EXAMPLE[name]), coerce(model, field, BACKEND_EXAMPLE[name])
    assert root == native, f"{name}: .env.example and backend/.env.example disagree"


@pytest.mark.parametrize("name", sorted(set(COMPOSE) & set(VARIABLES)))
def test_compose_defaults_match_examples(name: str) -> None:
    value = COMPOSE[name]
    if name in COMPOSE_FIXED:
        assert value == COMPOSE_FIXED[name], f"{name} must be fixed to {COMPOSE_FIXED[name]!r} in compose"
        return
    fallback = compose_default(value)
    assert fallback is not None, f"{name} must be passed as ${{{name}:-default}} in compose"
    model, field = VARIABLES[name]
    if ROOT_EXAMPLE.get(name, "") != "":
        assert coerce(model, field, fallback) == coerce(model, field, ROOT_EXAMPLE[name]), (
            f"{name}: compose default differs from .env.example"
        )


@pytest.mark.parametrize("name", sorted(set(BACKEND_EXAMPLE) & set(VARIABLES)))
def test_examples_match_code_defaults(name: str) -> None:
    model, field = VARIABLES[name]
    raw = BACKEND_EXAMPLE[name]
    if name in EXAMPLE_OVERRIDES or raw == "" or (model is Settings and field in {"database_url", "pipeline"}):
        return
    assert coerce(model, field, raw) == default(model, field), f"{name}: example value differs from the code default"


def test_overrides_are_still_needed() -> None:
    stale = [
        name
        for name in EXAMPLE_OVERRIDES
        if BACKEND_EXAMPLE.get(name, "") != ""
        and coerce(*VARIABLES[name], BACKEND_EXAMPLE[name]) == default(*VARIABLES[name])
    ]
    assert not stale, f"Remove overrides that now match the code default: {stale}"
