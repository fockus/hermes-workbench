"""Limits, fallback and pause (REQ-015 … REQ-018; design D-08, SPIKE.md § usage limit and 429).

The harness profile's patterns classify the error text of a failed run: a usage limit (with the reset
time the harness reported), a rate limit, or anything else, which is a normal failure. A usage limit
or a refused login moves the role to the next subscription model of its profile's fallback chain; a
reviewer never moves into the executor's model family and no step ever moves to a paid API. The
runner executes the waits (pause until the reset, jittered 5–15 minute backoff on a 429) with its
injected clock; this module only decides.
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .profiles import Profile

USAGE, RATE, REFUSED, OTHER = "usage", "rate", "refused", "other"
BACKOFF = (300.0, 900.0)  # seconds: a 429 waits 5 to 15 minutes
RESET_MARGIN = 60.0  # seconds past the reported reset before resuming
MAX_WAITS = 3  # pauses plus backoffs per step; then the last failure stands
FAMILIES = {"claude-code": "anthropic", "codex": "openai"}
CLOCK_TIME = re.compile(r"(?i)^(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*(?:\(([^)]+)\))?$")


@dataclass(frozen=True)
class Failure:
    kind: str  # usage | rate | refused | other
    resets_at: float | None = None  # epoch seconds, usage limits only


def classify(profile: Profile, text: str, resets_at: float | None, now: float) -> Failure:
    """`resets_at` is the reset a stream event reported (Claude's rate_limit_event); it beats the text."""
    if _any(profile.limits.get("usage", ()), text):
        return Failure(USAGE, resets_at if resets_at is not None else reset_time(profile, text, now))
    if _any(profile.limits.get("rate", ()), text):
        return Failure(RATE)
    return Failure(OTHER)


def reset_time(profile: Profile, text: str, now: float) -> float | None:
    for pattern in profile.limits.get("reset", ()):
        match = re.search(pattern, text, re.MULTILINE)
        if match and match.groupdict().get("reset"):
            when = parse_when(match.group("reset").strip(), now)
            if when is not None:
                return when
    return None


def parse_when(value: str, now: float) -> float | None:
    """Epoch seconds, ISO 8601, Codex's `Nov 21, 2026 3:15 PM` (local) or Claude's `3pm (UTC)` (next one)."""
    if re.fullmatch(r"\d{9,11}", value):
        return float(value)
    try:
        when = datetime.fromisoformat(value)
        return (when if when.tzinfo else when.astimezone()).timestamp()
    except ValueError:
        pass
    try:
        return time.mktime(time.strptime(value, "%b %d, %Y %I:%M %p"))
    except ValueError:
        pass
    match = CLOCK_TIME.match(value)
    zone = _zone(match[4]) if match else None
    if match is None or zone is None:
        return None
    hour = int(match[1]) % 12 + (12 if match[3].lower() == "pm" else 0)
    when = datetime.fromtimestamp(now, zone).replace(hour=hour, minute=int(match[2] or 0), second=0, microsecond=0)
    return (when if when.timestamp() > now else when + timedelta(days=1)).timestamp()


def family(harness: str, model: str | None) -> str:
    """Model family: the vendor behind a harness; Pi runs whatever provider its model names."""
    if harness == "pi":
        return (model or "").partition("/")[0] or "pi"
    return FAMILIES.get(harness, harness)


def backoff() -> float:
    return random.uniform(*BACKOFF)


class Chain:
    """The fallback walk of one role: its profile's chain in order, minus what it must not run (any Pi entry: Pi
    runs only on a paid API). `state` / `tried` carry the walk across a restart."""

    def __init__(self, entries: tuple[str, ...], start: tuple[str, str | None], avoid: str | None,
                 tried: list | None = None):
        self._left = [tuple(entry.split(":", 1)) for entry in entries]
        self._tried = {tuple(item) for item in tried} if tried else {start}
        self.avoid = avoid

    def next(self) -> tuple[str, str] | None:
        while self._left:
            harness, model = self._left.pop(0)
            if (harness, model) in self._tried or family(harness, model) == self.avoid:
                continue
            if harness == "pi":  # every Pi run is a paid API (auth._check_pi), never a fallback
                continue
            self._tried.add((harness, model))
            return harness, model
        return None

    def state(self) -> dict:
        return {"left": [":".join(entry) for entry in self._left], "tried": sorted(map(list, self._tried), key=str)}


def _any(patterns, text: str) -> bool:
    return any(re.search(p, text, re.MULTILINE) for p in patterns)


def _zone(name: str | None):
    if name is None:
        return datetime.now().astimezone().tzinfo
    if name.upper() in ("UTC", "GMT"):
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
