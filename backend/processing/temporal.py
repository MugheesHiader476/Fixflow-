"""Dates for retrieval: one normalized date per source, and the time intent of a search query.

Source dates come from provider metadata only (never from document text), so they say when a message was sent or a
file last changed, not when the events it describes happened. Query parsing is deliberately small and literal: it
recognises relative windows ("last week", "past 10 days", "since 2026-11-01") and recency words ("latest",
"current"). Month names and quarters ("in October", "Q3") stay ordinary keywords, because those usually describe the
events in a document rather than when it was written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime

RECENCY = re.compile(
    r"\b(latest|newest|most recent|recent(?:ly)?|current(?:ly)?|right now|up to date|up-to-date|last update|"
    r"so far|as of now|nowadays|these days)\b",
    re.IGNORECASE,
)
MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
UNITS = {"day": 1, "days": 1, "week": 7, "weeks": 7, "month": 30, "months": 30, "year": 365, "years": 365}
ISO_DATE = r"(\d{4})-(\d{2})-(\d{2})"
MONTH_YEAR = r"(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\.?\s+(\d{4})"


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


@dataclass(frozen=True)
class TimeIntent:
    start: datetime | None = None
    end: datetime | None = None
    recency: bool = False
    label: str = ""

    @property
    def window(self) -> bool:
        return self.start is not None or self.end is not None

    def contains(self, moment: datetime | None) -> bool:
        if moment is None:
            return False
        return (self.start is None or moment >= self.start) and (self.end is None or moment < self.end)


def day(value: date) -> datetime:
    return datetime(value.year, value.month, value.day, tzinfo=UTC)


def month_start(year: int, month: int) -> datetime:
    return datetime(year, month, 1, tzinfo=UTC)


def next_month(moment: datetime) -> datetime:
    return month_start(moment.year + (moment.month == 12), moment.month % 12 + 1)


def bound(text: str) -> datetime | None:
    """An explicit date in a since/after/before phrase: 2026-11-01 or November 2026."""
    found = re.fullmatch(ISO_DATE, text)
    if found:
        try:
            return day(date(int(found[1]), int(found[2]), int(found[3])))
        except ValueError:
            return None
    found = re.fullmatch(MONTH_YEAR, text, re.IGNORECASE)
    if found:
        return month_start(int(found[2]), MONTHS[found[1].casefold()])
    return None


def query_intent(question: str, now: datetime | None = None) -> TimeIntent:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    today = day(now.date())
    text = question.casefold()
    recency = bool(RECENCY.search(question))
    start: datetime | None = None
    end: datetime | None = None
    label = ""
    if re.search(r"\btoday\b", text):
        start, end, label = today, today + timedelta(days=1), "today"
    elif re.search(r"\byesterday\b", text):
        start, end, label = today - timedelta(days=1), today, "yesterday"
    elif found := re.search(r"\b(?:past|last|previous)\s+(\d{1,3})\s+(days?|weeks?|months?|years?)\b", text):
        start, label = now - timedelta(days=int(found[1]) * UNITS[found[2]]), found[0]
    elif found := re.search(r"\b(this|last|previous|past)\s+(week|month|year)\b", text):
        which, unit = found[1], found[2]
        if unit == "week":
            monday = today - timedelta(days=today.weekday())
            start, end = (monday, None) if which == "this" else (monday - timedelta(days=7), monday)
        elif unit == "month":
            first = month_start(today.year, today.month)
            previous = month_start(first.year - (first.month == 1), (first.month - 2) % 12 + 1)
            start, end = (first, None) if which == "this" else (previous, first)
        else:
            first = datetime(today.year, 1, 1, tzinfo=UTC)
            start, end = (first, None) if which == "this" else (first.replace(year=today.year - 1), first)
        label = found[0]
    pattern = r"\b(since|after|from|before|until|till)\s+(" + ISO_DATE + "|" + MONTH_YEAR + r")\b"
    for found in re.finditer(pattern, text, re.IGNORECASE):
        moment = bound(found[2])
        if moment is None:
            continue
        if found[1] in {"before", "until", "till"}:
            end = moment if found[1] == "before" else (next_month(moment) if re.search("[a-z]", found[2]) else
                                                         moment + timedelta(days=1))
        else:
            start = moment if found[1] != "after" else (
                next_month(moment) if re.search("[a-z]", found[2]) else moment + timedelta(days=1)
            )
        label = (label + " " + found[0]).strip()
    return TimeIntent(start=start, end=end, recency=recency, label=label)
