"""compaction-quality Hermes plugin entry point."""
import logging

from . import spill

logger = logging.getLogger(__name__)


def register(ctx) -> None:
    ctx.register_hook("transform_tool_result", spill.transform_tool_result)
    try:
        from . import engine
    except ImportError as exc:
        logger.warning("compaction: the stock ContextCompressor cannot be extended (%s); stock compressor stays", exc)
        return
    from .guard import helper_mismatches

    problems = engine.signature_mismatches() + helper_mismatches()
    if problems:
        logger.warning("compaction: stock ContextCompressor differs from the one the engine was built against "
                       "(%s); stock compressor stays", "; ".join(problems))
        return
    ctx.register_context_engine(engine.new_engine())
