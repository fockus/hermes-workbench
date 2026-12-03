"""Checks REQ-018, 025, 027, 029: the local service (127.0.0.1, one index per bot plus the shared wiki),
binary skip and the 2000-chunk cap, serialized WAL writes, and the status report."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import io
import json
import re
import threading
import time
from contextlib import redirect_stdout

import rc_contract_fixtures as fx
from rc_contract_harness import eventually, require
from rc_contract_plugin import FakeService, loaded
from rc_contract_service import FakeEmbedder, dump, query, running, store

WORDS = "alpha beta gamma delta epsilon zeta theta iota lambda sigma".split()


def _turn(profile: str, session_id: str, text: str) -> dict:
    return {"profile": profile, "session_id": session_id, "project_id": None,
            "messages": [{"role": "user", "text": text, "ts": time.time()}]}


def check_req_018(product, env, monkeypatch):
    r = "REQ-018"
    fx.write(fx.shared_wiki(env) / "wiki" / "yak.md", "# Yak\n\nthe yak shaving guide\n")
    (env.hermes_home / "profiles" / "work").mkdir(parents=True)
    with running(product, env) as svc:
        host = svc.host
        svc.post("/v1/index/turn", _turn("default", "s-018", "the dingo deploy checklist"))
        svc.post("/v1/index/turn", _turn("work", "s-018w", "the emu payroll export"))
        require(r, svc.find("yak shaving", "yak") and svc.find("dingo deploy", "dingo")
                and svc.find("emu payroll", "emu", profile="work"), "the service did not index its inputs")
    require(r, host == "127.0.0.1", "the service is bound to %r, not 127.0.0.1" % host)
    wiki_refs = [ref for (ref,) in query(env, "SELECT ref FROM sources", name="shared-wiki")]
    require(r, any(str(ref).endswith("yak.md") for ref in wiki_refs), "the shared wiki has no index of its own")
    default = [ref for (ref,) in query(env, "SELECT ref FROM sources")]
    work = [ref for (ref,) in query(env, "SELECT ref FROM sources", name="work")]
    require(r, "s-018" in default and "s-018w" in work and "s-018w" not in default
            and not any(str(ref).endswith("yak.md") for ref in default),
            "indexes are not kept one per bot plus one for the shared wiki: %r %r" % (default, work))


def _chunks(env, name: str) -> int:
    rows = query(env, "SELECT COUNT(*) FROM chunks c JOIN sources s ON c.source_id = s.id WHERE s.ref LIKE ?",
                 ("%" + name,))
    return rows[0][0] if rows else 0


def check_req_025(product, env, monkeypatch):
    r = "REQ-025"
    bank = fx.general_bank(env)
    section = " ".join(WORDS * 42)
    fx.write(bank / "huge.md", "".join("## Part %d\n\n%s\n\n" % (i, section) for i in range(2100)))
    fx.write(bank / "data.md", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(256)) * 8)
    fx.write(bank / "small.md", "# Small\n\nthe okapi field note\n")
    with running(product, env) as svc:
        require(r, svc.find("okapi field", "okapi", timeout=30), "the bank was not indexed")
        seen: list = []

        def notes() -> str:
            return (json.dumps(svc.status(), ensure_ascii=False) + dump(env)
                    + "\n".join(env.warnings)).replace(str(env.root), "")

        def settled():  # the decision on huge.md is recorded and its chunk count has stopped moving
            seen.append(_chunks(env, "huge.md"))
            return "huge.md" in notes() and len(seen) >= 3 and seen[-1] == seen[-2] == seen[-3]
        require(r, eventually(settled, 60, 0.3), "the chunk count of huge.md never settled: %r" % seen[-5:])
        recorded = notes()
    huge, binary = _chunks(env, "huge.md"), _chunks(env, "data.md")
    require(r, 0 <= huge <= 2000, "a document of more than 2000 chunks was indexed with %d chunks" % huge)
    require(r, binary == 0, "a binary document was indexed (%d chunks)" % binary)
    require(r, re.search(r"cap|2000|skip", recorded, re.I), "the 2000-chunk cap decision was not recorded")
    require(r, re.search(r"binar|skip", recorded, re.I), "the binary skip decision was not recorded")


def check_req_027(product, env, monkeypatch):
    r = "REQ-027"
    (env.hermes_home / "profiles" / "work").mkdir(parents=True)
    tokens = ["qq%03dzz" % i for i in range(24)]
    with running(product, env) as svc:
        codes: list = []

        def send(i: int) -> None:
            profile = "work" if i % 2 else "default"
            codes.append(svc.post("/v1/index/turn", _turn(profile, "s-%s-%d" % (profile, i), "marker %s" % tokens[i]))[0])
        threads = [threading.Thread(target=send, args=(i,)) for i in range(len(tokens))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)

        def landed():
            text = {name: " ".join(t for (t,) in query(env, "SELECT text FROM chunks", name=name))
                    for name in ("default", "work")}
            return all(tok in text["work" if i % 2 else "default"] for i, tok in enumerate(tokens))
        complete = eventually(landed, 10)
        status = svc.status()
    modes = {name: query(env, "PRAGMA journal_mode", name=name) for name in ("default", "work")}
    require(r, codes == [202] * len(tokens), "concurrent index calls were not all accepted: %r" % codes)
    require(r, complete, "concurrent writes to two bot indexes were lost")
    require(r, all(store(env, n).exists() and m and str(m[0][0]).lower() == "wal" for n, m in modes.items()),
            "the indexes are not in SQLite WAL mode: %r" % modes)
    errors = [i.get("last_error") for i in status.get("indexes") or [] if isinstance(i, dict)]
    require(r, not any(errors), "concurrent writes produced index errors: %r" % errors)


def check_req_029(product, env, monkeypatch):
    r = "REQ-029"
    fx.write(fx.general_bank(env) / "tern.md", "# Tern\n\nthe tern colony census\n")
    embedder = FakeEmbedder("fake/model-29")
    with running(product, env, embedder=embedder) as svc:
        svc.find("tern colony", "tern")
        status = svc.status()
    require(r, status.get("model") == "fake/model-29" and isinstance(status.get("loaded"), bool),
            "status does not report the model: %r" % {k: status.get(k) for k in ("model", "loaded")})
    mine = [i for i in status.get("indexes") or [] if isinstance(i, dict) and i.get("profile") == "default"]
    entry = mine[0] if mine else {}
    require(r, isinstance(entry.get("chunks"), int) and entry["chunks"] >= 1 and isinstance(entry.get("sources"), int)
            and entry["sources"] >= 1, "status does not report the index size: %r" % entry)
    require(r, entry.get("last_indexed") and "last_error" in entry, "status lacks freshness or last errors: %r" % entry)
    require(r, isinstance(status.get("rebuild"), dict) and isinstance(status.get("eval"), dict),
            "status lacks the rebuild state or the evaluation metrics: %r" % sorted(status))
    fake = FakeService()
    fake.status_body = {"model": "fake/model-29", "loaded": True, "rebuild": {"state": "idle"},
                        "indexes": [{"profile": "default", "chunks": 7, "sources": 2, "last_indexed": "2026-11-22",
                                     "last_error": "boom-29"}], "eval": {"frida": {"top5": 0.8, "p95_ms": 41.5, "peak_mb": 612}}}
    with loaded(product, env, fake=fake) as (surface, _fake):
        out = _recall_status(surface.ctx, r)
    for needle in ("fake/model-29", "7", "2026-11-22", "boom-29", "0.8", "41.5", "612"):
        require(r, needle in out, "`recall status` does not show %r: %r" % (needle, out[:400]))


def _recall_status(ctx, r: str) -> str:
    """``/recall status`` (slash command) or ``hermes recall status`` (CLI), whichever is registered."""
    require(r, "recall" in ctx.commands or "recall" in ctx.cli, "no `recall` slash or CLI command is registered")
    buf = io.StringIO()
    with redirect_stdout(buf):
        if "recall" in ctx.commands:
            from hermes_cli.plugin_command_dispatch import invoke_plugin_command
            result = invoke_plugin_command(ctx.commands["recall"], "status", source="cli", session_id="s",
                                           session_key="s", platform="cli")
        else:
            entry, parser = ctx.cli["recall"], argparse.ArgumentParser(prog="hermes recall")
            entry.setup_fn(parser)
            args = parser.parse_args(["status"])
            result = (entry.handler_fn or getattr(args, "func"))(args)
        if inspect.iscoroutine(result):
            result = asyncio.run(result)
    return buf.getvalue() + str(result or "")
