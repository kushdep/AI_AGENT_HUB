"""Strict five-field cron matching in an explicit IANA time zone."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def field_values(field: str, low: int, high: int) -> set[int]:
    result: set[int] = set()
    for part in field.split(","):
        span, _, step = part.partition("/")
        increment = int(step) if step else 1
        if increment < 1:
            raise ValueError("Cron step must be positive")
        if span == "*":
            start, end = low, high
        elif "-" in span:
            first, last = span.split("-", 1)
            start, end = int(first), int(last)
        else:
            start = int(span)
            end = high if step else start
        if not low <= start <= end <= high:
            raise ValueError("Cron field is out of range")
        result.update(range(start, end + 1, increment))
    return result


def parse_cron(expression: str) -> list[set[int]]:
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("Use five cron fields: minute hour day month weekday")
    return [
        field_values(f, low, high)
        for f, (low, high) in zip(fields, [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)], strict=True)
    ]


def matches(expression: str, instant: datetime, timezone: str = "UTC") -> bool:
    fields = parse_cron(expression)
    local = instant.astimezone(ZoneInfo(timezone))
    weekday = (local.weekday() + 1) % 7
    dom = local.day in fields[2]
    dow = weekday in fields[4] or (weekday == 0 and 7 in fields[4])
    raw = expression.split()
    day = (dom or dow) if raw[2] != "*" and raw[4] != "*" else dom and dow
    return local.minute in fields[0] and local.hour in fields[1] and local.month in fields[3] and day


def due_ticks(
    expression: str, timezone: str, last: datetime, now: datetime, misfire: str, cap: int = 60
) -> list[datetime]:
    ZoneInfo(timezone)
    parse_cron(expression)
    if misfire not in {"skip", "latest", "catch_up"}:
        raise ValueError("Unknown misfire policy")
    now = now.replace(second=0, microsecond=0)
    start = max(
        last.replace(second=0, microsecond=0) + timedelta(minutes=1), now - timedelta(minutes=cap - 1)
    )
    due = []
    while start <= now:
        if matches(expression, start, timezone):
            due.append(start)
        start += timedelta(minutes=1)
    if misfire == "skip":
        return [t for t in due if t == now]
    return due[-1:] if misfire == "latest" else due
