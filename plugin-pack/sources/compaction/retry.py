"""The route of the one summary retry (REQ-005): DeepSeek Flash through the provider the user's Hermes
config routes it by; no route means no retry (orchestrator decision, wave-1 dispatch 4)."""
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

RETRY_MODEL = "deepseek-v4.1-flash"
# Taken from the route that serves the flash model; its timeout and wire mode stay with the task that route
# belongs to, so the retry keeps the compression timeout (orchestrator fix, verifier cycle 1).
ROUTE_FIELDS = ("provider", "model", "base_url", "api_key")


def retry_route(config: Any) -> Optional[dict[str, Any]]:
    """The route the Hermes config gives ``RETRY_MODEL`` (main model, fallback providers, auxiliary
    tasks, in that order), as a pinned summary route; None when no provider serves it (REQ-005)."""
    if not isinstance(config, dict):
        return None
    main = config.get("model")
    routes = [{**main, "model": main.get("default")}] if isinstance(main, dict) else []
    routes += list(config.get("fallback_providers") or [])
    auxiliary = config.get("auxiliary")
    routes += list(auxiliary.values()) if isinstance(auxiliary, dict) else []
    for route in routes:
        if isinstance(route, dict) and route.get("model") == RETRY_MODEL and route.get("provider"):
            return {field: route[field] for field in ROUTE_FIELDS if route.get(field) not in (None, "")}
    return None


def configured_retry_route() -> Optional[dict[str, Any]]:
    """``retry_route`` of the live Hermes config, read without writing it; None when it cannot be read."""
    try:
        from hermes_cli.config import load_config_readonly

        return retry_route(load_config_readonly())
    except Exception as exc:  # an unreadable config must not turn a summary failure into a crash
        logger.warning("compaction: cannot read the Hermes config for the retry route (%s)", exc)
        return None
