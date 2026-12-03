"""The user's stock compression policy for the quality engine.

Hermes builds a plugin engine without its compression settings ("external engines own compaction policy";
only ``model_thresholds`` and the model reach it), so each per-agent copy reads them itself from the Hermes
config, read-only, and takes them as stock's constructor coerces them (``apply``). The keys, defaults and
coercions are those of stock's ``agent.agent_init._parse_compression_config``; that parser is not called
because it needs an agent and importing ``agent.agent_init`` loads the other installed plugins. The trigger
stays the tuned 75 % / 200000 tokens (``config_check``). Read per agent, as stock reads it.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _int(raw: Any, default: int) -> int:
    """Stock's strict int: a bool or a fractional float is the default."""
    if isinstance(raw, bool):
        return default
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _flag(cfg: dict[str, Any], key: str, default: bool) -> bool:
    return str(cfg.get(key, default)).lower() in {"true", "1", "yes"}


def from_config(config: Any) -> dict[str, Any]:
    """``ContextCompressor`` keywords for the ``compression`` section of ``config``, with stock's defaults."""
    cfg = config.get("compression") if isinstance(config, dict) else None
    cfg = cfg if isinstance(cfg, dict) else {}
    return {
        "protect_first_n": max(0, int(cfg.get("protect_first_n", 3))),
        "protect_last_n": int(cfg.get("protect_last_n", 20)),
        "summary_target_ratio": float(cfg.get("target_ratio", 0.20)),
        "abort_on_summary_failure": _flag(cfg, "abort_on_summary_failure", False),
        "proactive_prune_tokens": max(0, _int(cfg.get("proactive_prune_tokens", 0), 0)),
        "proactive_prune_min_result_chars": _int(cfg.get("proactive_prune_min_result_chars", 8000), 8000),
        "proactive_prune_min_reclaim_tokens": max(0, _int(cfg.get("proactive_prune_min_reclaim_tokens", 4096), 4096)),
        "min_tail_user_messages": max(1, _int(cfg.get("min_tail_user_messages", 1), 1)),
        "tail_mode": str(cfg.get("tail_mode", "lean")).strip().lower(),
    }


def configured() -> dict[str, Any]:
    """``from_config`` of the live Hermes config, read without writing it; {} (stock defaults) when it
    cannot be read or parsed."""
    try:
        from hermes_cli.config import load_config_readonly

        return from_config(load_config_readonly())
    except Exception as exc:  # an unreadable config keeps the stock defaults, never blocks the engine
        logger.warning("compaction: cannot read the compression policy from the Hermes config (%s); "
                       "stock defaults are used", exc)
        return {}


def apply(engine: Any, settings: dict[str, Any]) -> None:
    """``settings`` on ``engine``, coerced exactly as stock's constructor coerces them."""
    from agent.context_compressor import ContextCompressor

    coerced = ContextCompressor(model="", **settings)
    for name in settings:  # each keyword is stored under its own name
        setattr(engine, name, getattr(coerced, name))
