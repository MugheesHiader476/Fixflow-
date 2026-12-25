"""Dates for retrieval: one normalized date per source.

Source dates come from provider metadata only (never from document text), so they say when a message was sent or a
file last changed, not when the events it describes happened.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime


def parse_timestamp(value: object) -> datetime | None:
    """ISO 8601, RFC 2822 (email Date headers) or a Unix/Slack timestamp → aware UTC datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, int | float):
        number = float(value)
    else:
        text = str(value).strip()
        if not text or text.casefold() == "unknown":
            return None
        if re.fullmatch(r"\d{9,11}(?:\.\d+)?", text):
            number = float(text)
        else:
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                try:
                    parsed = parsedate_to_datetime(text)
                except (TypeError, ValueError, IndexError):
                    return None
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
    try:
        return datetime.fromtimestamp(number, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z") if value else None
