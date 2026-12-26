"""The golden-set evaluator fills connector settings for its own process; none may be a fixed credential value."""

import pytest

from backend.config import get_settings
from scripts import rag_eval

SECRETS = [f"CONNECTORS__{provider}_CLIENT_SECRET" for provider in ("GOOGLE", "SLACK", "GITHUB")]


def filled(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    for name in [*SECRETS, "CONNECTORS__GITHUB_PRIVATE_KEY", "CONNECTORS"]:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    rag_eval.placeholder_connector_settings()
    values = {name: str(rag_eval.get_settings_value(name)) for name in SECRETS}
    for name in [*SECRETS, "CONNECTORS__GITHUB_PRIVATE_KEY"]:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    return values


def test_placeholder_client_secrets_are_random_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = filled(monkeypatch), filled(monkeypatch)
    for name in SECRETS:
        assert len(first[name]) >= 32
        assert not first[name].startswith("golden-eval-")
        assert first[name] != second[name]
