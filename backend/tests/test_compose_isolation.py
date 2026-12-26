"""Compose network boundaries: the sandbox runner executes untrusted repository code and agent patches."""

from pathlib import Path

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]


def networks(service: dict[str, object]) -> set[str]:
    value = service.get("networks", ["default"])
    return set(value) if isinstance(value, (list, dict)) else {"default"}


def test_runner_reaches_only_the_backend() -> None:
    services = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    runner = networks(services["runner"])
    assert "default" not in runner, "the runner must not join the network of the database and Ollama"
    shared = {name for name, service in services.items() if name != "runner" and networks(service) & runner}
    assert shared == {"backend"}, f"services reachable from the runner: {sorted(shared)}"
    for name in ("db", "ollama", "frontend", "gateway"):
        assert not networks(services[name]) & runner, f"{name} is reachable from the sandbox runner"
    assert "default" in networks(services["backend"]), "the backend still needs the database"
