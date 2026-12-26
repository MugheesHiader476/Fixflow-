"""The backend image installs exactly the versions CI tests, with hashes."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PIN = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)", re.MULTILINE)


def pins(path: str) -> dict[str, str]:
    return {name.lower(): version for name, version in PIN.findall((ROOT / path).read_text())}


def test_backend_image_installs_the_hashed_runtime_lock() -> None:
    dockerfile = (ROOT / "Dockerfile.backend").read_text()
    installs = [line for line in dockerfile.splitlines() if "pip install" in line]
    assert installs, "Dockerfile.backend installs no Python packages"
    for line in installs:
        assert "--require-hashes" in line and "-r requirements.lock.txt" in line, line


def test_runtime_lock_matches_the_tested_dev_lock() -> None:
    runtime, dev = pins("requirements.lock.txt"), pins("requirements-dev.lock.txt")
    assert runtime, "requirements.lock.txt pins nothing"
    drift = {name: (version, dev.get(name)) for name, version in runtime.items() if dev.get(name) != version}
    assert not drift, f"runtime lock differs from the tested dev lock: {drift}"
    for name in ("fastapi", "sqlalchemy", "pypdf", "pdfplumber", "cryptography", "pyjwt"):
        assert name in runtime, f"{name} missing from the runtime lock"
