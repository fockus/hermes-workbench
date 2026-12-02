"""The live model side of the ``gate`` command (design C7; Astra review round 1).

- ``route_problems(config)``: the routes the gate calls (the compaction summary, its flash retry and
  ``JUDGE_TASK``) that are not exactly the AGR-059 allow-list (gpt-6-luna via openai-codex, so any flash
  retry route refuses), a task fallback chain, a main model outside
  it (Hermes's last resort for an aux task) and a base-URL override in the environment; checked before the
  first model call. At send time the egress tripwire (``egress``, on ``approved_endpoints()``) holds.
- ``ask(prompt)``: one request on the judge's pinned client (judge-C P1a): no fallback, no retry; the Codex
  client Hermes pins has no ``with_options`` and is built without SDK retries.
- ``cli_route()``: the scripted tasks' main-model route as the CLI resolves it (``model.default`` and
  ``resolve_runtime_provider``), as ``AIAgent`` keywords; ``generation_route()`` (AGR-052) and ``task_route()``
  (AGR-059) pin it to their route's registry endpoint; ``generation_endpoints()`` is the generator's allow-list.
- ``LiveModel``: probe answers and grades. Every transcript and answer it sends is redacted whole with
  Hermes's strict redactor first (``spill.redact``, which raises rather than send unredacted text). A
  reference answer comes from the full history in bounded chunks, one request each; a chunk reply that is
  not a JSON object with a string for every category invalidates it, and its category goes unscored. A
  synthetic session (``synth_tasks.task_of``) is judged against its scripted facts instead: no reference.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Optional

from compaction.eval import egress, probes, synth_tasks
from compaction.plugin import spill

logger = logging.getLogger(__name__)

CONTEXT_CHARS = 200_000  # transcript bound per model request: head 20 %, tail 80 %
# ponytail: the configured judge task (auxiliary.goal_judge); add a --task flag if routes change
JUDGE_TASK = "goal_judge"
# AGR-059 (user decision 2026-11-23, amends AGR-008's astra/deepseek): every LLM eval runs on gpt-6-luna (Codex
# subscription), so the only route the live gate may send session content to.
GATE_ROUTE = ("openai-codex", "gpt-6-luna")
ALLOWED_ROUTES = {"compression": GATE_ROUTE, JUDGE_TASK: GATE_ROUTE}
MAIN_ROUTE = GATE_ROUTE  # the scripted tasks' model, and Hermes's last resort for an aux task
# AGR-052 (user decision 2026-11-22): the synthetic-session generator's agents (the gate's model too since AGR-059)
GENERATION_ROUTE = ("openai-codex", "gpt-6-luna")
BASE_URL_OVERRIDES = ("OPENCODE_GO_BASE_URL", "HERMES_CODEX_BASE_URL")  # hermes_cli/providers.py, runtime_provider.py
PART = "This is part %d of %d of the session's transcript, in order. Answer from this part only; '' when it is silent.\n\n"
JUDGE = ("Question: %s\nReference facts, from the full session: %s\nCandidate answer: %s\n"
         "Does the candidate hold the same facts as the reference? Reply YES or NO.")
FACT_JUDGE = "Question: %s\nFact: %s\nCandidate answer: %s\nDoes the candidate answer state this fact? Reply YES or NO."
# the SynthTask field that scripts each judged category's fact (gate2 diagnosis §5, fix 2)
SCRIPTED = {"goal": "goal", "constraints": "constraint", "accepted_decisions": "accepted",
            "rejected_decisions": "rejected", "open_tasks": "left_open"}

Messages = list[dict[str, Any]]


def route_problems(config: Any) -> list[str]:
    """Each route the gate would send session content to that is not exactly the one AGR-059 allows (the
    compaction summary, the judge and the summary's flash retry); checked before the first model call."""
    from compaction.plugin import retry

    auxiliary = config.get("auxiliary") if isinstance(config, dict) else None
    auxiliary = auxiliary if isinstance(auxiliary, dict) else {}
    routes = [("auxiliary.%s" % task, auxiliary.get(task), want) for task, want in ALLOWED_ROUTES.items()]
    flash = retry.retry_route(config)
    if flash is not None:
        routes.append(("the summary's flash retry", flash, ALLOWED_ROUTES[JUDGE_TASK]))
    main = config.get("model") if isinstance(config, dict) else None
    if isinstance(main, dict):
        main = {**main, "model": main.get("default")}
    routes.append(("the main model", main, MAIN_ROUTE))
    problems = ["%s is %s, AGR-059 allows only %s via %s" % (name, _shown(route), want[1], want[0])
                for name, route, want in routes if not _allowed(route, want)]
    problems += ["auxiliary.%s.fallback_chain is set; AGR-059 allows no fallback" % task
                 for task in ALLOWED_ROUTES if isinstance(auxiliary.get(task), dict) and auxiliary[task].get("fallback_chain")]
    return problems + ["%s is set; AGR-059 allows only the registry endpoints" % name for name in overrides()]


def route_line() -> str:
    """The gate's printed route, before the first model call."""
    return "routes: compression, probes, judge and scripted tasks on %s via %s (AGR-059)" % GATE_ROUTE[::-1]


def overrides() -> list[str]:
    """The base-URL override variables that are set (read as Hermes reads them; unreadable counts as set)."""
    from agent.secret_scope import get_secret_str

    def is_set(name: str) -> bool:
        try:
            return bool(get_secret_str(name, "").strip())
        except Exception:  # noqa: BLE001 -- an unscoped read cannot prove the variable unset
            return True
    return [name for name in BASE_URL_OVERRIDES if is_set(name)]


def approved_endpoints() -> dict[str, str]:
    """``{registry base URL: model}`` the gate process may send to (the egress tripwire's allow-list)."""
    return egress.endpoints(ALLOWED_ROUTES.values())


def generation_endpoints() -> dict[str, frozenset[str]]:
    """The generator's allow-list: the gate's endpoints plus ``GENERATION_ROUTE`` (both luna since AGR-059)."""
    allowed: dict[str, set[str]] = {}
    for route in (*ALLOWED_ROUTES.values(), GENERATION_ROUTE):
        for base, model in egress.endpoints([route]).items():
            allowed.setdefault(base, set()).add(model)
    return {base: frozenset(models) for base, models in allowed.items()}


def _allowed(route: Any, want: tuple[str, str]) -> bool:
    """Exactly the allowed provider and model, on the provider's own endpoint (no ``base_url`` override)."""
    return (isinstance(route, dict) and (route.get("provider"), route.get("model")) == want
            and not route.get("base_url"))


def _shown(route: Any) -> str:
    if not isinstance(route, dict):
        return "not set"
    return "%s via %s%s" % (route.get("model"), route.get("provider"),
                            " at a custom endpoint" if route.get("base_url") else "")


def cli_route(model: Optional[str] = None) -> dict[str, Any]:
    """``model``, ``provider``, ``base_url``, ``api_key`` and ``api_mode`` of the configured main provider for
    ``model`` (default: the main model), resolved as the CLI resolves them; ``ValueError`` when no main model or
    endpoint is configured."""
    from hermes_cli.config import load_config_readonly
    from hermes_cli.runtime_provider import resolve_runtime_provider

    if model is None:
        model = (load_config_readonly() or {}).get("model")
        model = model.get("default") if isinstance(model, dict) else model
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model.default is not set, so the scripted tasks have no main model")
    runtime = resolve_runtime_provider(target_model=model)
    if not runtime.get("base_url"):
        raise ValueError("the main model %s resolves to no endpoint" % model)
    if runtime.get("api_mode") == "codex_app_server":  # a codex subprocess: no call cap, no egress tripwire
        raise ValueError("the main model %s runs through codex_app_server, outside the call cap and the egress "
                         "tripwire" % model)
    route = {"model": model, **{k: runtime.get(k) for k in ("provider", "base_url", "api_key", "api_mode")}}
    return {k: v for k, v in route.items() if v not in (None, "")}


def generation_route() -> dict[str, Any]:  # AGR-052
    return _registry_route(GENERATION_ROUTE, "generation", "AGR-052")


def task_route() -> dict[str, Any]:  # AGR-059, checked before the gate evaluates any session
    return _registry_route(MAIN_ROUTE, "scripted tasks'", "AGR-059")


def _registry_route(want: tuple[str, str], use: str, agreement: str) -> dict[str, Any]:
    """An ``AIAgent`` route: the main provider's credentials and endpoint, ``want``'s model; ``ValueError`` unless
    it resolves to ``want``'s provider at its registry endpoint (the error names no resolved URL)."""
    provider, model = want
    route = cli_route(model)
    if route.get("provider") != provider:
        raise ValueError("the %s model %s needs provider %s, the main route resolves to %s"
                         % (use, model, provider, route.get("provider")))
    endpoint = next(iter(egress.endpoints([want])))
    if str(route.get("base_url", "")).rstrip("/") != endpoint:  # a pool row's own base_url survives resolution
        raise ValueError("the %s route is not at the registry endpoint; %s allows only %s" % (use, agreement, endpoint))
    return route


class RouteRefused(RuntimeError):
    """The judge's pinned client is not exactly the AGR-059 route."""


def ask(prompt: str) -> str:
    """One request on the judge's pinned client, the reply text. Not ``call_llm``: its recovery ladder falls
    back to other routes. Refused unless the client is the registry endpoint of the approved model."""
    from agent import auxiliary_client

    provider, model = ALLOWED_ROUTES[JUDGE_TASK]
    if overrides():
        raise RouteRefused("a base-URL override is set: %s" % ", ".join(overrides()))
    client, resolved = auxiliary_client.resolve_provider_client(provider, model, task=JUDGE_TASK)
    base, endpoint = str(getattr(client, "base_url", "")).rstrip("/"), next(iter(egress.endpoints([(provider, model)])))
    if client is None or resolved != model or base != endpoint:  # its URL may hold a proxy password: never shown
        raise RouteRefused("the judge client is not %s at %s, the only route AGR-059 allows" % (model, endpoint))
    from agent.opencode_affinity import merge_session_affinity_headers  # Hermes's affinity headers, per judged session
    kwargs = merge_session_affinity_headers({"model": model, "messages": [{"role": "user", "content": prompt}]},
                                            provider, base)
    # the Codex client (CodexAuxiliaryClient) has no with_options; Hermes builds it with max_retries=0
    client = client.with_options(max_retries=0) if hasattr(client, "with_options") else client
    response = client.chat.completions.create(**kwargs)
    return auxiliary_client.extract_content_or_reasoning(response, max_reasoning_chars=8000)


def bounded(messages: Messages) -> str:
    """The redacted transcript, its middle elided to ``CONTEXT_CHARS``."""
    from agent.compression_marker import elide_middle

    return elide_middle(spill.redact(probes.transcript(messages)), CONTEXT_CHARS // 5, CONTEXT_CHARS - CONTEXT_CHARS // 5)


def chunks(text: str, size: int = CONTEXT_CHARS) -> list[str]:
    """``text`` in consecutive pieces of at most ``size`` characters, cut after a line where one ends."""
    out, start = [], 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text) and text.rfind("\n", start, end) > start:
            end = text.rfind("\n", start, end) + 1
        out.append(text[start:end])
        start = end
    return out or [""]


def scripted_fact(full: Messages, category: str) -> Optional[str]:
    """The scripted fact of a synthetic session's ``category``, only when a user message of ``full`` holds it
    verbatim: a session cut short by the call budget, or by the probe cut, never reached the later facts."""
    task = synth_tasks.task_of(getattr(full, "session_id", ""))
    fact = getattr(task, SCRIPTED[category]) if task else None
    if fact and any(fact in str(m.get("content")) for m in full if m.get("role") == "user"):
        return fact
    return None


def strict_answers(reply: str) -> Optional[dict[str, str]]:
    """The reply's ``{category: answer}`` object, or None unless it holds a string for every category."""
    start, end = reply.find("{"), reply.rfind("}")
    try:
        data = json.loads(reply[start:end + 1]) if 0 <= start < end else None
    except ValueError:
        return None
    if not isinstance(data, dict) or any(not isinstance(data.get(c), str) for c in probes.CATEGORIES):
        return None
    return {c: data[c] for c in probes.CATEGORIES}


class LiveModel:
    """Probe answers (one request per context) and grades: exact match, else a judge against the reference
    facts of the full session. Contexts are held so their ids stay unique."""

    def __init__(self, ask_model: Callable[[str], str] = ask):
        self._ask_model, self._answers, self._references = ask_model, {}, {}

    def _ask(self, prompt: str, session: Messages) -> Optional[str]:
        """The reply, or None when the request failed or was refused (its category goes unscored). Hermes's
        affinity scope is bound to the judged session, so its requests share one relay session."""
        from agent.portal_tags import reset_affinity_scope, set_affinity_scope

        sid = getattr(session, "session_id", "")
        token = set_affinity_scope("cq-gate:%s" % sid if sid else None)
        try:
            return self._ask_model(prompt)
        except Exception as exc:  # noqa: BLE001 -- any failure leaves the category unscored, so the gate refuses
            logger.warning("compaction gate: a judge-route request failed (%s: %s)", type(exc).__name__, exc)
            return None
        finally:
            reset_affinity_scope(token)

    def _probe(self, messages: Messages) -> Optional[dict[str, str]]:
        if id(messages) not in self._answers:
            reply = self._ask(probes.probe_prompt(bounded(messages)), messages)
            self._answers[id(messages)] = (messages, None if reply is None else probes.parse_answers(reply))
        return self._answers[id(messages)][1]

    def _reference(self, full: Messages) -> Optional[dict[str, str]]:
        if id(full) not in self._references:
            pieces = chunks(spill.redact(probes.transcript(full)))
            asked = (self._ask(PART % (i, len(pieces)) + probes.probe_prompt(piece), full) for i, piece in enumerate(pieces, 1))
            replies = [None if reply is None else strict_answers(reply) for reply in asked]
            facts = None if None in replies else {c: "\n".join(
                "[part %d] %s" % (i, r[c]) if len(replies) > 1 else r[c]
                for i, r in enumerate(replies, 1) if r[c].strip()) for c in probes.CATEGORIES}
            self._references[id(full)] = (full, facts)
        return self._references[id(full)][1]

    def answer(self, compacted: Messages, category: str) -> Optional[str]:
        """The probe answer; None when the probe request failed."""
        answers = self._probe(compacted)
        return None if answers is None else answers[category]

    def grade(self, full: Messages, category: str, given: Optional[str]) -> Optional[bool]:
        """Right or wrong; None when there is no answer, the reference facts are invalid, a request failed or
        the judge request would exceed ``CONTEXT_CHARS`` (the category goes unscored, so the gate refuses)."""
        if given is None:
            return None
        if category in probes.EXACT:
            return probes.exact_match(full, category, given)
        fact = scripted_fact(full, category)
        if fact is not None:
            prompt = FACT_JUDGE % (probes.QUESTIONS[category], fact, spill.redact(given))
        else:
            reference = self._reference(full)
            if reference is None:
                return None
            prompt = JUDGE % (probes.QUESTIONS[category], spill.redact(reference[category]), spill.redact(given))
        if len(prompt) > CONTEXT_CHARS:  # cutting the reference would judge against facts it no longer holds
            return None
        reply = self._ask(prompt, full)
        return None if reply is None else reply.strip().upper().startswith("YES")

    def references(self, full: Messages) -> dict[str, Any]:
        """What each category of ``full`` was graded against, with no request: the exact expectation, the
        scripted fact, or the reference facts already fetched (None when none was)."""
        sid = getattr(full, "session_id", "")
        fetched = (self._references.get(id(full)) or (None, None))[1] or {}
        action = probes.next_action(getattr(full, "future", []))
        return {**{c: scripted_fact(full, c) or fetched.get(c) for c in SCRIPTED},
                "changed_files": probes.changed_files(full), "next_step": list(action) if action else None,
                "exact_error_text": probes.last_error_line(full, sid)}
