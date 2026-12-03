"""QualityCompressor: the stock Hermes ``ContextCompressor`` with the compaction-quality changes.

Stock code runs for everything not overridden here (spec REQ-001). Every attribute this class
defines overrides a stock one, so ``signature_mismatches()`` can check all of them against the
installed stock class at register time; a mismatch keeps the stock compressor (REQ-002). Each addition
runs through ``guard.or_stock``: if it fails, stock's own result stands and one warning is logged.
"""
import logging
from typing import Any, Optional

from agent.context_compressor import (
    _ACTIVE_TASK_MAX_CHARS,
    _PRUNE_MIN_CHARS,
    _SUMMARY_END_MARKER,
    HISTORICAL_TASK_HEADING,
    TAIL_MAX_CONTEXT_FRACTION,
    ContextCompressor,
    _classify_summary_failure,
    _content_text_for_contains,
    _is_summary_access_or_quota_error,
    _redact_compaction_text,
    classify_api_error,
    pin_summary_route,
)

from agent.model_metadata import estimate_tokens_rough

from . import attempts, carry, errortail, keep, originals, policy, quoting, resume, sections, shrink, spill, tail
from .config_check import APPLIED_CONFIG, THRESHOLD_PERCENT, THRESHOLD_TOKENS_CAP, check_config  # noqa: F401
from .guard import or_stock, override_mismatches
from .resume import CURRENT_WORK_NEXT_STEP
from .retry import RETRY_MODEL, configured_retry_route

logger = logging.getLogger(__name__)

ENGINE_NAME = "quality"
TAIL_TOKENS = 25_000
# Deterministic sections the engine owns; the prefix also matches stock's lean user-message section.
OWN_SECTIONS = ("## File Index", "## Tool Journal", "## User Messages")
_CRITICAL_CONTEXT = "\n\n## Critical Context"
ERROR_TAILS = "Failed tool outputs in the turns above (exact text for the summary's errors):\n"

# What stock wraps around the summary in context (handoff prefix, end marker, the task snapshot at its
# longest): the 12000-token cap holds for the whole summary message (REQ-015).
SUMMARY_CAP_TOKENS = shrink.CAP_TOKENS - estimate_tokens_rough("%s\n\n%s\n\n%s\n%s" % (
    ContextCompressor._with_summary_prefix(""), _SUMMARY_END_MARKER, HISTORICAL_TASK_HEADING, "x" * _ACTIVE_TASK_MAX_CHARS))


class QualityCompressor(ContextCompressor):
    """Stock compressor plus the flash retry, the placeholder fallback, the concurrency skip, the
    Current Work / Next Step template, error tails, the 25000-token tail, the deterministic
    sections and the priority shrink."""

    @property
    def name(self) -> str:
        return ENGINE_NAME

    @property
    def tail_token_budget(self) -> int:
        """25000 tokens (REQ-013) within stock's tail share of small windows; stock's cut keeps the last turn."""
        if self._tail_token_budget is None:
            budget = TAIL_TOKENS
            if self.context_length > 0:
                budget = min(budget, int(self.context_length * TAIL_MAX_CONTEXT_FRACTION))
            self._tail_token_budget = max(1, budget)
        return self._tail_token_budget

    @tail_token_budget.setter
    def tail_token_budget(self, value: int) -> None:
        self._tail_token_budget = value

    def clone_for_agent(self) -> "QualityCompressor":
        """Stock's per-agent copy under the user's stock compression policy (``policy``)."""
        clone = super().clone_for_agent()
        or_stock("reading the compression policy", None, lambda _: policy.apply(clone, policy.configured()))
        return clone

    @classmethod
    def _summary_template_sections(cls, _section: dict[str, str], summary_budget: int, _session_log_section: str) -> str:
        """Stock template plus Current Work and Next Step, before Critical Context (REQ-007)."""
        def add(text: str) -> str:
            if _CRITICAL_CONTEXT not in text:
                return text + CURRENT_WORK_NEXT_STEP
            return text.replace(_CRITICAL_CONTEXT, CURRENT_WORK_NEXT_STEP + _CRITICAL_CONTEXT, 1)

        return or_stock("the Current Work / Next Step template", super()._summary_template_sections(
            _section, summary_budget, _session_log_section), add)

    def _generate_summary(
        self, turns_to_summarize: list[dict[str, Any]], focus_topic: Optional[str] = None,
        memory_context: str = "", bypass_cooldown: bool = False,
    ) -> Optional[str]:
        """Stock's summary inside one attempt: entered from ``compress`` it is that compaction's; entered directly
        (stock's prepared worker) it gets its own, so its flash retry and error tails stay one attempt's."""
        with attempts.outermost():
            return super()._generate_summary(turns_to_summarize, focus_topic=focus_topic,
                                             memory_context=memory_context, bypass_cooldown=bypass_cooldown)

    def _serialize_records_for_summary(self, turns: list[dict[str, Any]]) -> list[str]:
        """Stock records; the error tail of each failed tool is kept aside on the attempt for its prompt (REQ-011)."""
        def tails(_: list) -> list[str]:
            found = (errortail.error_tail(_content_text_for_contains(m.get("content")), self._session_id,
                                          m.get("tool_call_id"))
                     for m in originals.restore(self, turns) if m.get("role") == "tool")
            return [_redact_compaction_text(tail) for tail in found if tail]

        attempts.current().error_tails = or_stock("collecting the error tails", [], tails)
        return super()._serialize_records_for_summary(turns)

    def _build_summary_prompt(
        self, content_to_summarize: str, summary_budget: int, focus_topic: Optional[str], memory_context: str,
        has_user_turn: bool,
    ) -> list[dict[str, str]]:
        """Stock prompt plus one block with the failed tools' last 40 lines and spill paths, bounded newest first
        (``errortail.tails_block``). The block sits outside the records because stock samples oversized input
        and may elide a failed tool's record."""
        messages = super()._build_summary_prompt(content_to_summarize, summary_budget, focus_topic, memory_context,
                                                 has_user_turn)
        tails = attempts.current().error_tails  # not consumed: stock builds the prompt more than once
        if not (tails and messages and isinstance(messages[-1].get("content"), str)):
            return messages

        def add(prompt: list[dict[str, str]]) -> list[dict[str, str]]:
            block = ERROR_TAILS + errortail.tails_block(tails)
            return prompt[:-1] + [{**prompt[-1], "content": prompt[-1]["content"] + "\n\n" + block}]

        return or_stock("the error-tail block", messages, add)

    def _augment_summary_lean(self, summary: str, turns_to_summarize: list[dict[str, Any]]) -> str:
        """Stock's lean sections, with the File Index, Tool Journal and User Messages built here in place
        of stock's user-message section and of any copy the model wrote, each merged with the previous
        summary's own (``carry``); then the shrink to the cap. The placeholder goes through this seam
        too (REQ-006, REQ-012, REQ-014, REQ-015). A summary whose never-drop content cannot fit the cap raises
        ``shrink.OversizedSummary``: the history is kept unchanged."""
        over: list[shrink.OversizedSummary] = []

        def add(stock: str) -> str:
            turns = originals.restore(self, turns_to_summarize)
            summary = resume.ensure(shrink.drop_sections(stock, OWN_SECTIONS), turns)
            previous = getattr(self, "_previous_summary", None)
            fixed = (carry.file_index(previous, sections.build_file_index(turns)),
                     carry.tool_journal(previous, *sections.build_tool_journal(turns)))
            session, earlier = getattr(self, "_session_id", "") or "", carry.earlier_users(previous)

            def build(users_budget: int) -> str:
                own = fixed + (sections.render_user_messages(turns, session, earlier, users_budget),)
                blocks = "\n\n".join(block for block in own if block)
                built = summary.rstrip("\n") + "\n\n" + blocks if blocks else summary
                return spill.redact(_redact_compaction_text(built))  # one final pass over all of it

            try:
                return shrink.fit_summary(build, sections.USER_MESSAGES_BUDGET, SUMMARY_CAP_TOKENS)
            except shrink.OversizedSummary as exc:
                over.append(exc)
                return stock

        out = or_stock("the deterministic sections", super()._augment_summary_lean(summary, turns_to_summarize), add)
        if over:
            raise over[0]
        return out

    def _prune_old_tool_results(
        self, messages: list[dict[str, Any]], protect_tail_count: int,
        protect_tail_tokens: int | None = None, min_prune_chars: int = _PRUNE_MIN_CHARS,
    ) -> tuple[list[dict[str, Any]], int]:
        """Stock prune, after keeping the failed and spilled bodies it is about to stub (``originals``)."""
        or_stock("keeping tool bodies", None, lambda _: originals.remember(self, messages))
        return super()._prune_old_tool_results(messages, protect_tail_count, protect_tail_tokens, min_prune_chars)

    def _demote_stale_tail_tools(self, messages: list[dict[str, Any]], tail_start: int) -> list[dict[str, Any]]:
        """Stock demotion, except the last turn's tool results: the tail keeps that turn verbatim (REQ-013)."""
        demoted = super()._demote_stale_tail_tools(messages, tail_start)
        source = attempts.current().source or messages  # the rows before stock's prune stubbed any of them
        return or_stock("keeping the last turn verbatim", demoted, lambda rows: tail.keep_last_turn(
            source, rows, tail.turn_start(messages, tail_start, self._find_last_user_message_idx), tail_start,
            self.tail_token_budget))

    def compress(
        self, messages: list[dict[str, Any]], current_tokens: Optional[int] = None, focus_topic: Optional[str] = None,
        force: bool = False, memory_context: str = "", bypass_cooldown: bool = False,
    ) -> list[dict[str, Any]]:
        """Stock compaction, skipped (messages unchanged) while the same session is compacting (``attempts``)."""
        with attempts.admit(self) as attempt:
            if attempt is None:
                logger.warning("compaction: session %s is already compacting; skipped a concurrent compaction",
                               self._session_id)
                return messages
            attempt.source = messages  # the rows before stock's prune stubs any of them
            previous = getattr(self, "_previous_summary", None)
            or_stock("keeping tool bodies", None, lambda _: originals.remember(self, messages))
            try:
                out = super().compress(
                    messages, current_tokens=current_tokens, focus_topic=focus_topic, force=force,
                    memory_context=memory_context, bypass_cooldown=bypass_cooldown,
                )
                or_stock("forgetting compacted tool bodies", None, lambda _: originals.forget_compacted(self, out))
                return out
            except shrink.OversizedSummary as exc:  # the placeholder path: no summary failure left to abort on
                logger.warning("compaction: %s; the history is kept unchanged", exc)
                keep.history(self, previous)
                return messages

    def _on_summary_failure(
        self, e: Exception, turns_to_summarize: list[dict[str, Any]], focus_topic: Optional[str], memory_context: str,
    ) -> Optional[str]:
        """First failure: one retry on DeepSeek Flash through the provider the config routes it by, or
        none when nothing routes it (REQ-005). Second failure: stock bookkeeping without its main-model
        retry, so ``compress`` falls through to the placeholder."""
        from agent.auxiliary_client import AuxiliaryExplicitCancellation
        from agent.conversation_compression import _raise_if_stale_attempt

        _raise_if_stale_attempt(self)
        attempt = attempts.current()
        if isinstance(e, shrink.OversizedSummary):  # deterministic: a retry would not fit either
            logger.warning("compaction: %s; the history is kept unchanged", e)
            attempt.keep_history = True
            return None
        verdict = classify_api_error(e)
        # The terminal class is the attempt's own: stock clears its shared flags when an overloaded retry
        # escalates its overload streak, which must not turn a network or access failure into a placeholder.
        if _is_summary_access_or_quota_error(e, verdict):
            attempt.terminal.add(attempts.AUTH)
        if _classify_summary_failure(e, verdict).streaming_closed:
            attempt.terminal.add(attempts.NETWORK)
        route = None
        if not attempt.retrying and not isinstance(e, AuxiliaryExplicitCancellation):
            route = configured_retry_route()
            if route is None:
                logger.warning("compaction: summary call failed (%s); %s is not routed in the Hermes config, "
                               "so no retry", e, RETRY_MODEL)
        if route is not None:
            logger.warning("compaction: summary call failed (%s); retrying once on %s via %s",
                           e, RETRY_MODEL, route["provider"])
            attempt.retrying = True
            try:
                with pin_summary_route(route):
                    return self._generate_summary(spill.redact_messages(turns_to_summarize), focus_topic=focus_topic,
                                                  memory_context=memory_context)  # Flash: decoded redaction
            finally:
                attempt.retrying = False
        fallen_back = getattr(self, "_summary_model_fallen_back", False)
        self._summary_model_fallen_back = True  # the flash retry replaces stock's main-model retry
        try:
            return super()._on_summary_failure(e, turns_to_summarize, focus_topic, memory_context)
        finally:
            self._summary_model_fallen_back = fallen_back

    def on_session_start(self, session_id: str, **kwargs) -> None:
        """A compaction's session rotation continues the lineage (kept bodies follow it); any other start
        begins a new one. A plain rebind to another session is caught by ``originals`` itself."""
        rotating = kwargs.get("boundary_reason") == "compression" and kwargs.get("old_session_id") == self._session_id
        if not rotating:
            originals.clear(self)
        super().on_session_start(session_id, **kwargs)
        if rotating:
            originals.adopt(self)

    def on_session_end(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        originals.clear(self)
        super().on_session_end(session_id, messages)

    def on_session_reset(self) -> None:
        originals.clear(self)
        super().on_session_reset()

    @classmethod
    def _latest_user_task_snapshot(cls, messages: list[dict[str, Any]]) -> Optional[str]:
        """Stock snapshot over real user rows only: delegation and keep-going notices are not tasks (REQ-016).
        Carrier delimiters in the request are escaped, or stock would cut the handoff at them."""
        real = or_stock("filtering synthetic rows", messages, lambda rows: [m for m in rows if not sections.is_synthetic(m)])
        snapshot = super()._latest_user_task_snapshot(real)
        return quoting.escape(snapshot) if snapshot else snapshot

    def _abort_on_summary_failure(
        self, telemetry: dict[str, Any], n_skipped: int, previous_summary_before_scan: Optional[str],
    ) -> bool:
        """Network and access/quota failures abort exactly as stock does (#29559: messages unchanged, no
        placeholder). Every other class after the flash retry (empty, truncated, malformed, overloaded or 5xx)
        becomes the stock placeholder with the deterministic sections, where stock would abort (REQ-006,
        decided 2026-11-20), unless the user configured ``abort_on_summary_failure``."""
        attempt = attempts.current()
        if attempt.keep_history:
            keep.history(self, previous_summary_before_scan, telemetry)
            return True
        for flag in attempt.terminal:  # restored for stock's abort and its telemetry class
            setattr(self, flag, True)
        if self.abort_on_summary_failure or any(getattr(self, flag, False) for flag in attempts.TERMINAL):
            return super()._abort_on_summary_failure(telemetry, n_skipped, previous_summary_before_scan)
        return False


def new_engine() -> QualityCompressor:
    """The engine instance the plugin registers; ``clone_for_agent`` and ``update_model`` set it up per agent."""
    return QualityCompressor(model="", threshold_percent=THRESHOLD_PERCENT, threshold_tokens_cap=THRESHOLD_TOKENS_CAP)


def signature_mismatches(stock: type = ContextCompressor, ours: type = QualityCompressor) -> list[str]:
    """Every override whose stock counterpart is missing or has another kind or signature."""
    return override_mismatches(stock, ours)
