"""The egress tripwire of the ``gate`` command (judge-C P1b; AGR-008).

While ``tripwire(allowed)`` is active, process-wide (every thread), an ``httpx`` request is sent only when
its URL lies under one of the ``allowed`` registry endpoints and its JSON body names that endpoint's
approved model; anything else raises ``EgressRefused`` before any bytes are sent. As a backstop for
clients that do not use ``httpx``, a name lookup of any host outside those endpoints fails. Hermes's
recovery ladder may try every fallback it knows; each one outside the allow-list is refused.

This exists because Hermes has no veto on its own model routing (``upstream.md``): a configured route can
be checked before the run, but the ladder, a retry or an environment override chooses at send time.
"""
from __future__ import annotations

import contextlib
import json
import socket
import threading
from collections import Counter
from typing import Iterable, Iterator, Mapping, Optional, Union
from urllib.parse import urlsplit


class EgressRefused(RuntimeError):
    """A request or name lookup outside the approved routes."""


def endpoints(routes: Iterable[tuple[str, str]]) -> dict[str, str]:
    """``{registry base URL: model}`` of each approved ``(provider, model)``, from Hermes's provider
    registry, never from the config (a config ``base_url`` is the override this guards against)."""
    from hermes_cli.auth import PROVIDER_REGISTRY

    return {PROVIDER_REGISTRY[provider].inference_base_url.rstrip("/"): model for provider, model in routes}


def _body_model(request) -> Optional[str]:
    try:
        body = json.loads(request.content)
    except Exception:  # noqa: BLE001 -- a streamed, empty or non-JSON body names no model: refused
        return None
    model = body.get("model") if isinstance(body, dict) else None
    return model if isinstance(model, str) else None


@contextlib.contextmanager
def tripwire(allowed: Mapping[str, Union[str, frozenset[str]]]) -> Iterator[Counter]:
    """``allowed`` maps an endpoint to its approved model or models. Yields
    ``Counter({("sent" | "refused", host, model): n})``; restores the clients on exit."""
    import httpx

    models = {base: frozenset([want]) if isinstance(want, str) else frozenset(want) for base, want in allowed.items()}
    counts: Counter = Counter()
    lock = threading.Lock()
    hosts = {urlsplit(base).hostname for base in allowed}
    send, asend, lookup = httpx.Client.send, httpx.AsyncClient.send, socket.getaddrinfo

    def check(request) -> None:
        url, model = str(request.url), _body_model(request)
        ok = any((url == base or url.startswith(base + "/")) and model in want for base, want in models.items())
        with lock:
            counts[("sent" if ok else "refused", request.url.host, model)] += 1
        if not ok:
            raise EgressRefused("egress refused: %s for model %r is not an approved route" % (request.url.host, model))

    def guarded_send(self, request, *args, **kwargs):
        check(request)
        return send(self, request, *args, **{**kwargs, "follow_redirects": False})  # a hop is never re-checked

    async def guarded_asend(self, request, *args, **kwargs):
        check(request)
        return await asend(self, request, *args, **{**kwargs, "follow_redirects": False})

    def guarded_lookup(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name is not None and name not in hosts:
            with lock:
                counts[("refused", name, None)] += 1
            raise socket.gaierror("egress refused: %s is not an approved host" % name)
        return lookup(host, *args, **kwargs)

    httpx.Client.send, httpx.AsyncClient.send, socket.getaddrinfo = guarded_send, guarded_asend, guarded_lookup
    try:
        yield counts
    finally:
        httpx.Client.send, httpx.AsyncClient.send, socket.getaddrinfo = send, asend, lookup


def report(counts: Counter) -> list[str]:
    """One line per (verdict, host, model): the run's evidence of where session content went."""
    return ["egress %s: %s model %s: %d request(s)" % (kind, host, model, n)
            for (kind, host, model), n in sorted(counts.items(), key=lambda kv: tuple(map(str, kv[0])))]
