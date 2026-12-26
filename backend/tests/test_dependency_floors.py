"""Security floors for libraries that parse untrusted uploads, checked against the installed and locked versions."""

import re
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# package -> first release that fixes the newest advisory we know of
FLOORS = {"pypdf": (7, 2, 0)}


def parts(value: str) -> tuple[int, ...]:
    return tuple(int(piece) for piece in re.findall(r"\d+", value)[:3])


def test_installed_parsers_meet_security_floors() -> None:
    for package, floor in FLOORS.items():
        assert parts(version(package)) >= floor, f"{package} {version(package)} is below {floor}"


def test_lock_pins_meet_security_floors() -> None:
    lock = (ROOT / "requirements-dev.lock.txt").read_text()
    for package, floor in FLOORS.items():
        pinned = re.search(rf"^{package}==([^\s\\]+)", lock, re.MULTILINE)
        assert pinned and parts(pinned.group(1)) >= floor, f"{package} lock pin is below {floor}"
