"""Proactive owner notifications over the Telegram Bot API (ADR-005 / AGR-005).

**What is notified.** By default two events, and only two: a ``subagent_stop`` whose status is
``failed`` or ``error`` (a child that really broke), and the registry sweep's ``running -> stale``
flip — an agent nobody has seen for six hours, the "blocked threshold" of ADR-005. Completed and
interrupted children are **not** notified by default: dozens of children finish every hour, and
completion spam would be worse than silence. Both stay available through the ``events`` setting.

**Settings.** The plugin reads ``settings.notify`` via ``ctx.get_config("notify", None)``. Delivery
requires explicit ``enabled: true``, a valid numeric Telegram chat ID, and no validation errors.
Defaults leave delivery off. Invalid fields fall back to typed defaults and are reported by key
and expected value type or choices, never by raw value. See the schema in ``plugin.yaml``.

**Delivery.** One module-level seam, ``_post(url, data, timeout)``, wrapping ``urllib``; a 5 s
timeout; nothing else in the package touches the network. Hooks never call it: they filter, compose,
scrub, take a rate-limit token and append to a bounded deque, then return (sub-millisecond). A single
daemon thread (``agents-board-notify``) owns every HTTP call and dies when the queue empties; the
next event starts a new one. A send failure is caught per message and logged as a class name only —
never the URL and never the exception text, because the URL carries the bot token and urllib's
errors can echo it. A notification can therefore never break a hook and never leaks the token.

**Token.** ``TELEGRAM_BOT_TOKEN`` from the process env: the gateway loads ``~/.hermes/.env`` at
startup (``gateway/run.py:1562-1565``) and hooks run inside that process. It is read per send (a
rotated ``.env`` is picked up), used only to build the URL in memory, and never stored, logged or
written to a file. ``scripts/mb-notify-test.sh`` is the one sanctioned real-network path; the suite
monkeypatches ``_post``, so tests never open a socket.

**Rate limit and quiet hours.** A process-memory token bucket (``max_per_hour``, default 10),
refilled continuously; a dropped event costs one debug line and nothing else. Quiet hours (off by
default; ``23:00``–``08:00`` local time when enabled) are checked *before* the bucket, so a
suppressed event never spends a token. The window is start-inclusive, end-exclusive, and wraps
midnight when ``start > end``; ``start == end`` is an empty window (never quiet). An ``urgent``
copy (an ``agents_msg {urgent: true}`` delivery) has its OWN bucket (``urgent_max_per_hour``,
default 20) and deliberately ignores quiet hours: an urgent message exists to break through.

**Text.** One plain-text line (no ``parse_mode``), at most 300 characters: agent kind, id, status,
duration (for a stale flip: how long the agent has been quiet) and the scrubbed task, passed through
``scrub.clean`` again even though the board already scrubbed it — defense in depth, because the
message leaves the process.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Deque, List, Mapping, Optional, Tuple

try:  # the plugin package
    from .scrub import clean
except ImportError:  # standalone: mb-inbox.sh may import this module outside a package
    from scrub import clean

log = logging.getLogger(__name__)

TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
API_ROOT = "https://api.telegram.org"
THREAD_NAME = "agents-board-notify"
TIMEOUT = 5.0            # seconds; the Bot API is fast or it is not coming
MAX_TEXT = 300           # one-line notification budget (Telegram allows 4096; a phone preview does not)
MAX_TASK = 200           # task characters kept before the whole line is clipped
MAX_ID = 96              # sender/recipient id characters kept in an urgent line
MAX_QUEUE = 32           # pending notifications; beyond this the oldest is dropped
DEFAULT_CHAT_ID = ""
DEFAULT_MAX_PER_HOUR = 10
DEFAULT_URGENT_MAX_PER_HOUR = 20  # its own bucket: urgent copies break through, but not forever
MAX_PER_HOUR_LIMIT = 1000
DEFAULT_QUIET_START, DEFAULT_QUIET_END = "23:00", "08:00"
# Every status a notification may name. The defaults are the two real problems plus the stale flip;
# ``completed``/``interrupted`` are opt-in because a busy hour finishes dozens of children.
NOTIFY_EVENTS = ("failed", "error", "stale", "completed", "interrupted")
DEFAULT_EVENTS = ("failed", "error", "stale")
STALE = "stale"

_MAX_CHAT_ID = (1 << 52) - 1  # Telegram chat IDs have at most 52 significant bits.
_CHAT = re.compile(r"-?[0-9]{1,16}")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _chat_id(value: Any) -> Optional[str]:
    if type(value) is str:
        if not value:
            return DEFAULT_CHAT_ID  # explicitly unset is safe, but cannot authorize delivery
        if not _CHAT.fullmatch(value):
            return None
        value = int(value)
    if type(value) is int and 0 < abs(value) <= _MAX_CHAT_ID:
        return str(value)
    return None


def duration(ms: Any) -> str:
    """``duration_ms`` as a compact human span: ``9s``, ``1m34s``, ``7h00m``; ``""`` when unknown."""
    try:
        seconds = max(int(ms) // 1000, 0)
    except (TypeError, ValueError):
        return ""
    if seconds < 60:
        return "%ds" % seconds
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return "%dm%02ds" % (minutes, seconds)
    hours, minutes = divmod(minutes, 60)
    return "%dh%02dm" % (hours, minutes)


def compose(kind: Any, agent_id: Any, status: Any, task: Any = "", duration_ms: Any = None) -> str:
    """The one-line notification: ``agents-board: <kind> <id> <status> [in|(quiet)] <span>: <task>``.

    Scrubbed and clipped again here even though the board stored scrubbed fields: this text leaves
    the process, so it is cleaned at the boundary, not only at the store.
    """
    state = str(status or "")
    head = "agents-board: %s %s %s" % (str(kind or "") or "agent", str(agent_id or "") or "?",
                                       state or "?")
    span = duration(duration_ms)
    if span:
        head += (" (quiet %s)" % span) if state == STALE else (" in %s" % span)
    body = clean(task, MAX_TASK)
    line = head + (": " + body if body else "")
    return clean(line, MAX_TEXT)


def urgent_text(sender: Any, recipient: Any, text: Any) -> str:
    """The owner copy of an urgent agent message: ``🔔 urgent от <sender> к <to>: <text>``.

    Scrubbed at this boundary even though the inbox already stored a scrubbed record: the text
    leaves the process, and the line is clipped to the one-line notification budget.
    """
    line = ("🔔 urgent от %s к %s: %s" % (clean(sender, MAX_ID), clean(recipient, MAX_ID),
                                          clean(text, MAX_TASK)))
    return clean(line, MAX_TEXT)


def in_quiet_hours(config: "NotifyConfig", moment: Optional[datetime] = None) -> bool:
    """Is ``moment`` (local time, default now) inside the configured quiet window?"""
    if not config.quiet_enabled:
        return False
    now = moment or datetime.now()
    current = "%02d:%02d" % (now.hour, now.minute)
    start, end = config.quiet_start, config.quiet_end
    if start == end:
        return False  # an empty window
    if start < end:
        return start <= current < end
    return current >= start or current < end  # wraps midnight


@dataclass(frozen=True)
class NotifyConfig:
    """Validated notification settings; ``problems`` names every value that fell back to a default."""

    enabled: bool = False
    chat_id: str = DEFAULT_CHAT_ID
    events: Tuple[str, ...] = DEFAULT_EVENTS
    max_per_hour: int = DEFAULT_MAX_PER_HOUR
    urgent_max_per_hour: int = DEFAULT_URGENT_MAX_PER_HOUR
    quiet_enabled: bool = False
    quiet_start: str = DEFAULT_QUIET_START
    quiet_end: str = DEFAULT_QUIET_END
    problems: Tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        problems = list(self.problems)
        if type(self.enabled) is not bool:
            problems.append("notify.enabled: expected a boolean (true or false)")
            object.__setattr__(self, "enabled", False)

        chat_id = _chat_id(self.chat_id)
        if chat_id is None:
            problems.append("notify.chat_id: expected a nonzero Telegram integer or ASCII decimal string (up to 52 bits)")
            chat_id = DEFAULT_CHAT_ID
        object.__setattr__(self, "chat_id", chat_id)

        events = DEFAULT_EVENTS
        if isinstance(self.events, (list, tuple)):
            kept: List[str] = []
            for index, item in enumerate(self.events):
                name = item.strip().lower() if isinstance(item, str) else ""
                if name not in NOTIFY_EVENTS:
                    problems.append("notify.events[%d]: expected one of %s"
                                    % (index, ", ".join(NOTIFY_EVENTS)))
                elif name not in kept:
                    kept.append(name)
            events = tuple(kept)
        else:
            problems.append("notify.events: expected a list")
        object.__setattr__(self, "events", events)

        if type(self.max_per_hour) is not int or not 1 <= self.max_per_hour <= MAX_PER_HOUR_LIMIT:
            problems.append("notify.max_per_hour: expected an integer in 1..%d" % MAX_PER_HOUR_LIMIT)
            object.__setattr__(self, "max_per_hour", DEFAULT_MAX_PER_HOUR)

        if (type(self.urgent_max_per_hour) is not int
                or not 1 <= self.urgent_max_per_hour <= MAX_PER_HOUR_LIMIT):
            problems.append("notify.urgent_max_per_hour: expected an integer in 1..%d"
                            % MAX_PER_HOUR_LIMIT)
            object.__setattr__(self, "urgent_max_per_hour", DEFAULT_URGENT_MAX_PER_HOUR)

        if type(self.quiet_enabled) is not bool:
            problems.append("notify.quiet_hours.enabled: expected a boolean (true or false)")
            object.__setattr__(self, "quiet_enabled", False)
        start = self.quiet_start.strip() if type(self.quiet_start) is str else ""
        end = self.quiet_end.strip() if type(self.quiet_end) is str else ""
        valid_start, valid_end = bool(_TIME.fullmatch(start)), bool(_TIME.fullmatch(end))
        if not valid_start:
            problems.append("notify.quiet_hours.start: expected an HH:MM string (24-hour clock)")
        if not valid_end:
            problems.append("notify.quiet_hours.end: expected an HH:MM string (24-hour clock)")
        if not (valid_start and valid_end):
            object.__setattr__(self, "quiet_enabled", False)
            start, end = DEFAULT_QUIET_START, DEFAULT_QUIET_END
        object.__setattr__(self, "quiet_start", start)
        object.__setattr__(self, "quiet_end", end)
        object.__setattr__(self, "problems", tuple(problems))

    @property
    def can_send(self) -> bool:
        return self.enabled is True and bool(self.chat_id) and not self.problems

    @classmethod
    def from_ctx(cls, ctx: Any) -> "NotifyConfig":
        """Read ``settings.notify`` through the plugin context; a context without one gets defaults."""
        getter = getattr(ctx, "get_config", None)
        if not callable(getter):
            return cls()
        try:
            raw = getter("notify", None)
        except Exception:  # noqa: BLE001 - unreadable settings mean defaults, never a crash
            return cls(problems=("notify: expected readable settings",))
        return cls.from_mapping(raw)

    @classmethod
    def from_mapping(cls, raw: Any) -> "NotifyConfig":
        """Read the nested settings; the constructor validates both this and direct input."""
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            return cls(problems=("notify: expected a mapping",))

        quiet = raw.get("quiet_hours", {})
        problems: Tuple[str, ...] = ()
        if not isinstance(quiet, Mapping):
            problems = ("notify.quiet_hours: expected a mapping",)
            quiet = {}
        return cls(enabled=raw.get("enabled", False), chat_id=raw.get("chat_id", DEFAULT_CHAT_ID),
                   events=raw.get("events", DEFAULT_EVENTS),
                   max_per_hour=raw.get("max_per_hour", DEFAULT_MAX_PER_HOUR),
                   urgent_max_per_hour=raw.get("urgent_max_per_hour", DEFAULT_URGENT_MAX_PER_HOUR),
                   quiet_enabled=quiet.get("enabled", False),
                   quiet_start=quiet.get("start", DEFAULT_QUIET_START),
                   quiet_end=quiet.get("end", DEFAULT_QUIET_END), problems=problems)

    @classmethod
    def from_home(cls, home: Any) -> "NotifyConfig":
        """Read the gateway's own ``plugins.entries.agents-board.settings.notify`` from config.yaml.

        This is the CLI path (``mb-inbox.sh --urgent``) where no plugin context exists. The legacy
        ``config:`` subtree is read when ``settings:`` has no notify block, exactly like
        ``ctx.get_config``. A malformed file is reported by location, never by value.
        """
        try:
            import yaml
        except ImportError:
            return cls(problems=("config.yaml: PyYAML is not available",))
        path = Path(home) / "config.yaml"
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except Exception:  # noqa: BLE001 - YAML errors can quote the offending input
            return cls(problems=("config.yaml: expected readable YAML",))
        location = "config.yaml"
        for key in ("plugins", "entries", "agents-board"):
            if not isinstance(data, dict):
                return cls(problems=("%s: expected a mapping" % location,))
            if key not in data:
                return cls()
            data = data[key]
            location = key if location == "config.yaml" else "%s.%s" % (location, key)
        if not isinstance(data, dict):
            return cls(problems=("%s: expected a mapping" % location,))
        for key in ("settings", "config"):
            if key not in data:
                continue
            block = data[key]
            if not isinstance(block, dict):
                return cls(problems=("%s.%s: expected a mapping" % (location, key),))
            if "notify" in block:
                return cls.from_mapping(block["notify"])
        return cls()


def export_env_token(home: Any) -> str:
    """Put ``TELEGRAM_BOT_TOKEN`` in this process's env from env or ``$HERMES_HOME/.env``.

    The value is never printed, stored or returned to a caller outside this module. An external
    CLI invocation has no gateway process, so the gateway's own .env file is the fallback.
    """
    token = str(os.environ.get(TOKEN_ENV) or "").strip()
    if not token:
        try:
            lines = (Path(home) / ".env").read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return ""
        for line in lines:
            name, _, value = line.partition("=")
            if name.strip() == TOKEN_ENV:
                token = value.strip().strip('"').strip("'")
                break
    if token:
        os.environ[TOKEN_ENV] = token
    return token


class TokenBucket:
    """``per_hour`` events per hour, refilled continuously, held in process memory only."""

    def __init__(self, per_hour: int, clock: Callable[[], float] = time.monotonic):
        self.per_hour = max(int(per_hour), 1)
        self.capacity = float(self.per_hour)
        self.tokens = self.capacity
        self._clock = clock
        self._last = clock()

    def take(self) -> bool:
        """Spend one token; ``False`` when the bucket is empty (the event is dropped)."""
        now = self._clock()
        self.tokens = min(self.capacity,
                          self.tokens + max(now - self._last, 0.0) * self.capacity / 3600.0)
        self._last = now
        if self.tokens < 1.0:
            return False
        self.tokens -= 1.0
        return True


def _post(url: str, data: bytes, timeout: float) -> Any:
    """The one HTTP call in this package: POST ``data`` to ``url``; return the parsed Bot API reply.

    Tests monkeypatch this seam and may return ``None``; a missing reply body is not a failed send.
    """
    request = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except (UnicodeDecodeError, ValueError):
        return None


class Notifier:
    """Filter + rate-limit + queue in the hook thread; one daemon thread owns the network."""

    def __init__(self, config: NotifyConfig, clock: Callable[[], float] = time.monotonic,
                 local_now: Callable[[], datetime] = datetime.now):
        self.config = config
        self.bucket = TokenBucket(config.max_per_hour, clock)
        # The urgent copy has its own bucket: failure noise can never starve it, and vice versa.
        self.urgent_bucket = TokenBucket(config.urgent_max_per_hour, clock)
        self._local_now = local_now
        self._queue: Deque[str] = deque()
        self._lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        self.dropped = 0  # events the bucket refused: debug-logged, never retried
        self.urgent_dropped = 0

    # -- the hook side --------------------------------------------------

    def event(self, *, status: Any, kind: Any = "", agent_id: Any = "", task: Any = "",
              duration_ms: Any = None) -> bool:
        """Queue one notification for a finished agent; ``True`` when it was queued. Never raises."""
        try:
            return self._event(status=status, kind=kind, agent_id=agent_id, task=task,
                               duration_ms=duration_ms)
        except Exception as exc:  # noqa: BLE001 - a notification never fails a hook
            log.debug("agents-board: notification dropped (%s)", type(exc).__name__)
            return False

    def _event(self, *, status: Any, kind: Any, agent_id: Any, task: Any,
               duration_ms: Any) -> bool:
        config = self.config
        if not config.can_send:
            return False
        if str(status or "") not in config.events:
            return False
        if not str(agent_id or "").strip():
            return False  # a notification with no subject is not worth a phone buzz
        if in_quiet_hours(config, self._local_now()):
            log.debug("agents-board: notification suppressed by quiet hours")
            return False
        text = compose(kind, agent_id, status, task, duration_ms)
        if not text:
            return False
        if not self.bucket.take():
            self.dropped += 1
            log.debug("agents-board: notification rate limit reached (%d/h, %d dropped)",
                      config.max_per_hour, self.dropped)
            return False
        return self._enqueue(text)

    def urgent(self, *, sender: Any, recipient: Any, text: Any) -> str:
        """Queue the owner's copy of an urgent agents_msg; never raises.

        Returns ``queued``, ``notify_disabled`` or ``rate_limited`` so the tool/CLI reply can be
        honest about the copy. Quiet hours deliberately do not apply: an urgent message exists to
        break through, and its own bucket (default 20/h) bounds the noise.
        """
        try:
            return self._urgent(sender, recipient, text)
        except Exception as exc:  # noqa: BLE001 - a notification never fails the send of record
            log.debug("agents-board: urgent notification dropped (%s)", type(exc).__name__)
            return "error"

    def _urgent(self, sender: Any, recipient: Any, text: Any) -> str:
        config = self.config
        if not config.can_send:
            return "notify_disabled"
        line = urgent_text(sender, recipient, text)
        if not line:
            return "notify_disabled"
        if not self.urgent_bucket.take():
            self.urgent_dropped += 1
            log.debug("agents-board: urgent rate limit reached (%d/h, %d dropped)",
                      config.urgent_max_per_hour, self.urgent_dropped)
            return "rate_limited"
        return "queued" if self._enqueue(line) else "error"

    def _enqueue(self, text: str) -> bool:
        """Append and make sure one sender is running; the lock closes the empty-queue race."""
        with self._lock:
            if len(self._queue) >= MAX_QUEUE:
                self._queue.popleft()  # drop the oldest: the newest is the most relevant
                log.debug("agents-board: notification queue full; dropped the oldest")
            self._queue.append(text)
            worker = self._worker
            if worker is None or not worker.is_alive():
                worker = threading.Thread(target=self._drain, name=THREAD_NAME, daemon=True)
                self._worker = worker
                worker.start()
        return True

    def _drain(self) -> None:
        """The sender thread: one send at a time, every exception contained, exits when empty."""
        while True:
            with self._lock:
                if not self._queue:
                    self._worker = None  # under the lock, so _enqueue can never miss a wakeup
                    return
                text = self._queue.popleft()
            try:
                self.send(text)
            except Exception as exc:  # noqa: BLE001 - the thread must survive anything
                log.debug("agents-board: notification send crashed (%s)", type(exc).__name__)

    def flush(self, timeout: float = TIMEOUT) -> None:
        """Wait for the current sender to finish (tests and the manual script only; hooks never join)."""
        worker = self._worker
        if worker is not None:
            worker.join(timeout)

    # -- the network side ----------------------------------------------

    @staticmethod
    def _token() -> str:
        """The bot token from the process env; never logged, never stored."""
        return str(os.environ.get(TOKEN_ENV) or "").strip()

    def send(self, text: str, receipt: Optional[dict] = None) -> bool:
        """POST one message synchronously if authorized; ``False`` if not sent.

        ``receipt`` is an optional caller-owned dict: a successful call fills ``ok``,
        ``message_id`` and ``chat_id`` from the same Bot API reply. Hooks pass nothing, so their
        bool contract is unchanged; ``scripts/mb-notify-test.sh`` passes one to print the receipt.
        """
        if not self.config.can_send:
            return False
        token = self._token()
        if not token:
            log.debug("agents-board: %s is not set; notification not sent", TOKEN_ENV)
            return False
        url = "%s/bot%s/sendMessage" % (API_ROOT, token)
        body = urllib.parse.urlencode({"chat_id": self.config.chat_id, "text": text}).encode("utf-8")
        try:
            reply = _post(url, body, TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - a notification never raises, never echoes the URL
            log.debug("agents-board: notification send failed (%s)", type(exc).__name__)
            return False
        if receipt is not None:
            data = reply if isinstance(reply, Mapping) else {}
            result = data.get("result")
            result = result if isinstance(result, Mapping) else {}
            chat = result.get("chat")
            chat = chat if isinstance(chat, Mapping) else {}
            receipt["ok"] = bool(data.get("ok", True))
            receipt["message_id"] = result.get("message_id")
            receipt["chat_id"] = chat.get("id")
        return True
