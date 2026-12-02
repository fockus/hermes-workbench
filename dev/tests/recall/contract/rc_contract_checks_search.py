"""Checks REQ-009..012: scope filtering, scope=all, hybrid ranking with headers and the wiki hop, and
the optional reranker - over the service HTTP API, plus the scope the plugin sends."""

from __future__ import annotations

import math
import re
import time

import rc_contract_fixtures as fx
from rc_contract_harness import require
from rc_contract_plugin import loaded
from rc_contract_service import FakeEmbedder, query, running

HEADER = re.compile(r"^\[wiki · \S.* · \d{4}-\d{2}-\d{2} · wiki:shared\]$")


def _corpus(env):
    shop, fintech = fx.project(env, "shop"), fx.project(env, "fintech", folder_bank=False)
    fx.write(shop.bank / "notes" / "retries.md", "# Retries\n\nretries use exponential backoff\n")
    fx.write(fintech.bank / "notes" / "ledger.md", "# Ledger\n\nthe pelican ledger closes daily\n")
    fx.write(fx.general_bank(env) / "delays.md", "# Retries\n\nretries in the general bank use a fixed delay\n")
    fx.write(fx.shared_wiki(env) / "wiki" / "retry-policy.md", "# Retries\n\nwiki overview of the retries policy\n")
    return shop, fintech


def _fintech_session(svc) -> None:
    svc.post("/v1/index/turn", {"profile": "default", "session_id": "s-fin", "project_id": "fintech", "messages": [
        {"role": "user", "text": "how did we do retries in fintech", "ts": time.time()},
        {"role": "assistant", "text": "fintech retries use a circuit breaker", "ts": time.time()}]})
    svc.find("fintech retries circuit breaker", "circuit", "project", "fintech")


def _sent_scope(product, env, cwd, args):
    with loaded(product, env, cwd=cwd) as (surface, fake):
        surface.tool()(args)
        bodies = [s["body"] or {} for s in fake.searches()]
    return bodies[0] if bodies else {}


def check_req_009(product, env, monkeypatch):
    r = "REQ-009"
    shop, _ = _corpus(env)
    with running(product, env) as svc:
        _fintech_session(svc)
        svc.find("retries exponential backoff", "exponential", "project", "shop")
        in_shop = svc.hits("how did we do retries", "project", "shop")
        outside = svc.hits("how did we do retries", "general")
        ledger = svc.find("pelican ledger", "pelican", "project", "fintech")
    require(r, ledger and ledger.get("scope") == "project:fintech",
            "the bank of a project without a folder bank ($HERMES_HOME/projects/<slug>) is not project:fintech: %r"
            % ledger)
    scopes = {h.get("scope") for h in in_shop}
    require(r, any(str(h.get("ref")).endswith("retries.md") for h in in_shop), "the shop note is not found from shop")
    require(r, scopes <= {"project:shop", "wiki:shared"} and "wiki:shared" in scopes,
            "a shop search is not limited to the project and the shared wiki: %r" % sorted(map(str, scopes)))
    out_scopes = {h.get("scope") for h in outside}
    require(r, out_scopes <= {"general", "wiki:shared"} and "general" in out_scopes,
            "a search outside projects is not limited to the bot bank and the shared wiki: %r" % out_scopes)
    body = _sent_scope(product, env, shop.folder, {"query": "how did we do retries"})
    scope = body.get("scope") or {}
    require(r, scope.get("kind") in ("folder", "project") and scope.get("project_id") == "shop"
            and not body.get("all_scopes"),
            "the plugin did not send the shop project as the current scope: %r" % body)
    loose = env.work / "loose"
    fx.write(loose / ".memory-bank" / "notes" / "x.md", "# X\n\nloose note\n")
    body = _sent_scope(product, env, loose, {"query": "how did we do retries"})
    require(r, (body.get("scope") or {}).get("kind") == "folder",
            "an unregistered folder with its own .memory-bank was not sent as a folder scope: %r" % body)
    body = _sent_scope(product, env, env.work, {"query": "how did we do retries"})
    require(r, (body.get("scope") or {}).get("kind") == "general", "outside projects the scope is not general: %r" % body)


def check_req_010(product, env, monkeypatch):
    r = "REQ-010"
    shop, _ = _corpus(env)
    (env.hermes_home / "profiles" / "other").mkdir(parents=True)
    with running(product, env) as svc:
        _fintech_session(svc)
        svc.post("/v1/index/turn", {"profile": "other", "session_id": "s-oth", "project_id": None, "messages": [
            {"role": "user", "text": "how did we do retries in other bot", "ts": time.time()}]})
        require(r, svc.find("retries in other bot", "s-oth", profile="other"), "the other bot's turn was not indexed")
        svc.find("retries exponential backoff", "exponential", "project", "shop")
        wide = svc.hits("how did we do retries", "project", "shop", all_scopes=True)
    require(r, not any(h.get("ref") == "s-oth" for h in wide), "all_scopes leaked another bot")
    fin = [h for h in wide if h.get("ref") == "s-fin"]
    require(r, fin and fin[0].get("scope") == "project:fintech",
            "all_scopes did not return the fintech session labelled with its scope: %r" % wide)
    require(r, any(str(h.get("ref")).endswith("retries.md") for h in wide), "all_scopes lost the shop note")
    body = _sent_scope(product, env, shop.folder, {"query": "how did we do retries", "scope": "all"})
    require(r, body.get("all_scopes") is True, "recall_search scope=all did not ask for all_scopes: %r" % body)


class _RrfEmbedder(FakeEmbedder):
    """Dense ranks the three herd pages baobab > cedar > acacia for any `gazelle` query; every other
    text keeps its bag-of-words vector outside the two dimensions the herd pages use."""

    PAGES = {"baobab": (1.0, 0.0), "cedar": (0.8, 0.6), "acacia": (0.6, 0.8)}

    def _vector(self, text: str) -> list[float]:
        low = text.lower()
        fixed = next((v for word, v in self.PAGES.items() if word in low), None)
        if fixed is None and "gazelle" in low:
            fixed = (1.0, 0.0)
        if fixed is not None:
            return [0.0] * (self.dimensions - 2) + list(fixed)
        vec = super()._vector(text)[:-2] + [0.0, 0.0]
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


def check_req_011(product, env, monkeypatch):
    r = "REQ-011"
    wiki = fx.shared_wiki(env) / "wiki"
    fx.write(wiki / "page-a.md", "# Kiwi\n\nkiwi orchard planning for spring, see [Irrigation](page-b.md) and "
                                 "[[page-b]]\n")
    fx.write(wiki / "page-b.md", "# Irrigation\n\nirrigation schedule notes for the dry season\n")
    for word, body in (("acacia", "gazelle gazelle gazelle"), ("baobab", "gazelle gazelle grass"),
                       ("cedar", "gazelle grass grass")):
        fx.write(wiki / ("herd-%s.md" % word), "# Herd\n\n%s %s grass grass\n" % (body, word))
    with running(product, env, embedder=_RrfEmbedder()) as svc:
        svc.find("kiwi orchard planning", "kiwi")
        hits = svc.hits("kiwi orchard planning")
        svc.find("gazelle", "herd-cedar")
        refs = [str(h.get("ref")) for h in svc.hits("gazelle")]
    # BM25 ranks acacia, baobab, cedar (term frequency), dense baobab, cedar, acacia: RRF (k=60) gives
    # baobab, acacia, cedar.
    order = [name for ref in refs for name in ("herd-acacia", "herd-baobab", "herd-cedar") if name in ref]
    require(r, order == ["herd-baobab", "herd-acacia", "herd-cedar"],
            "BM25 and dense results are not fused by RRF (expected baobab, acacia, cedar): %r" % order)
    a = next((h for h in hits if str(h.get("ref")).endswith("page-a.md")), None)
    b = next((h for h in hits if str(h.get("ref")).endswith("page-b.md")), None)
    require(r, a and {"bm25", "dense"} <= set(a.get("channels") or ()),
            "the matching page is not fused from BM25 and dense results: %r" % a)
    require(r, b and "graph" in (b.get("channels") or ()), "the linked wiki page was not added by one hop: %r" % b)
    headers = [h for (h,) in query(env, "SELECT header FROM chunks", name="shared-wiki")]
    require(r, headers and all(HEADER.match(h or "") for h in headers),
            "chunks lack the `[source · ref · date · scope]` header: %r" % headers[:2])


def _number(text: str) -> str | None:
    found = re.search(r"number (\d+)", str(text))
    return found.group(1) if found else None


def check_req_012(product, env, monkeypatch):
    r = "REQ-012"
    for i in range(25):
        fx.write(fx.general_bank(env) / ("tapir-%02d.md" % i),
                 "# Tapir %d\n\ntapir habitat survey number %d %s\n" % (i, i, "forest " * i))
    with running(product, env) as svc:
        svc.find("tapir habitat survey", "tapir")
        plain = [h.get("ref") for h in svc.hits("tapir habitat survey", k=10)]
    seen: list = []

    def reranker(query_text, fragments):
        seen.append(list(fragments))
        return [float(i) for i in range(len(fragments))]

    with running(product, env, reranker=reranker) as svc:
        ranked = svc.hits("tapir habitat survey", k=10)
    require(r, seen, "the enabled reranker was never called")
    require(r, len(seen[-1]) == 20, "the reranker did not get the top 20 fused hits: %d" % len(seen[-1]))
    require(r, ranked and _number(ranked[0].get("fragment")) == _number(seen[-1][-1]),
            "the hit the reranker scored highest is not first")
    require(r, [h.get("ref") for h in ranked] != plain, "enabling the reranker did not reorder the hits")
