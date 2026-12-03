"""Never worse than stock when the engine's own code fails (REQ-002).

- ``override_mismatches(stock, ours)``: each override whose stock counterpart is missing or has another
  kind or signature.
- ``helper_mismatches()``: each stock private helper the engine calls that is missing or takes other
  parameters than the engine passes. ``register`` then keeps the stock compressor, as it does for a
  changed override.
- ``or_stock(label, stock, add)``: ``add(stock)``, or ``stock`` with one warning when ``add`` raises.
  Every engine addition runs through it, so a bug or a drift the startup check cannot see (a changed
  return shape, say) gives stock's own result instead of an exception out of ``compress``.
"""
from __future__ import annotations

import importlib
import inspect
import logging
from typing import Any, Callable, Optional, TypeVar

logger = logging.getLogger(__name__)
T = TypeVar("T")

# module -> {helper (``Class.attr`` for a method): the parameter names the engine relies on, None: presence only}
HELPERS: dict[str, dict[str, Optional[tuple[str, ...]]]] = {
    "agent.context_compressor": {
        "_content_text_for_contains": ("content",), "_redact_compaction_text": ("text",),
        "pin_summary_route": ("route",), "_synthetic_user_row": ("content",), "_typed_user_text": ("content",),
        "_is_summary_access_or_quota_error": ("exc", "verdict"), "classify_api_error": None,
        "_classify_summary_failure": ("e", "verdict"), "_SUMMARY_END_MARKER": None, "_MERGED_SUMMARY_DELIMITER": None,
        "ContextCompressor._with_summary_prefix": ("summary",),
        "ContextCompressor._is_context_summary_message": ("message",),
        "ContextCompressor._find_last_user_message_idx": ("self", "messages", "head_end"),
        "ContextCompressor._generate_summary": (
            "self", "turns_to_summarize", "focus_topic", "memory_context", "bypass_cooldown"),
    },
    "agent.conversation_compression": {
        "_extract_steer_text_from_message": ("message",), "_is_real_user_message": ("message",),
        "_raise_if_stale_attempt": ("compressor",), "_caller_attempt_is_current": ("compressor",),
        "_working_attempt_is_current": ("compressor", "generation"),
        "_COMPRESSOR_ATTEMPT_GENERATION": None,
    },
    "agent.auxiliary_client": {"AuxiliaryExplicitCancellation": None},
    "agent.redact": {"redact_derived_text": ("text",)},
}


def _shape(attr: Any):
    """Comparable shape of a class attribute: the kind plus (name, kind, default) per parameter."""
    if isinstance(attr, property):
        return "property"
    wrapper = type(attr).__name__ if isinstance(attr, (staticmethod, classmethod)) else "method"
    func = attr.__func__ if isinstance(attr, (staticmethod, classmethod)) else attr
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return wrapper, None
    return wrapper, tuple((p.name, p.kind, p.default) for p in params)


def override_mismatches(stock: type, ours: type) -> list[str]:
    """Every override whose stock counterpart is missing or has another kind or signature."""
    problems = []
    for name, attr in vars(ours).items():
        if name.startswith("__"):
            continue
        try:
            stock_attr = inspect.getattr_static(stock, name)
        except AttributeError:
            problems.append("stock %s.%s is missing" % (stock.__name__, name))
            continue
        if _shape(stock_attr) != _shape(attr):
            problems.append("stock %s.%s changed its signature" % (stock.__name__, name))
    return problems


def helper_mismatches(helpers: dict = HELPERS) -> list[str]:
    """Each helper of ``helpers`` that is missing or whose parameter names differ."""
    problems = []
    for module_name, names in helpers.items():
        module = importlib.import_module(module_name)
        for dotted, params in names.items():
            target = module
            try:
                for part in dotted.split("."):
                    target = getattr(target, part)
            except AttributeError:
                problems.append("stock %s.%s is missing" % (module_name, dotted))
                continue
            if params is None:
                continue
            try:
                found = tuple(inspect.signature(target).parameters)
            except (TypeError, ValueError):
                found = None
            if found != params:
                problems.append("stock %s.%s changed its signature" % (module_name, dotted))
    return problems


def or_stock(label: str, stock: T, add: Callable[[T], T]) -> T:
    """``add(stock)``; when it raises, one warning and ``stock`` unchanged."""
    try:
        return add(stock)
    except Exception as exc:  # any failure of our addition must leave stock's behaviour, not an exception
        logger.warning("compaction: %s failed (%s: %s); the stock result is used", label, type(exc).__name__, exc)
        return stock
