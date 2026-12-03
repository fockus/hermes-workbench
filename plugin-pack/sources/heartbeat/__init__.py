"""kanban-heartbeat: ``hermes heartbeat tick | install | status``.

The tick is plain Python run by one stock no-agent cron job; it never imports a model client. Modules
load lazily from the handler, so registering the plugin costs a Hermes process nothing.
"""

from __future__ import annotations

from functools import partial

HELP = "Kanban heartbeat: find stuck tasks on every board (tick), install its cron job, show its state"


def _setup(parser) -> None:
    sub = parser.add_subparsers(dest="heartbeat_command")
    sub.add_parser("tick", help="one heartbeat pass over every kanban board (run by the cron job)")
    sub.add_parser("install", help="create or update the heartbeat cron job (every 10 min, no agent)")
    sub.add_parser("status", help="show the cron job, the stock contract probe and the journal size")


def track_harness(manager, sessions, step, *, grant=None):
    from .delivery import harness_tracker

    return harness_tracker(manager, sessions, step) if grant is None else harness_tracker(manager, sessions, step, grant=grant)


def register(ctx) -> None:
    def dispatch(**kwargs):
        from .delivery import dispatch

        dispatch(ctx, **kwargs)

    def child_event(kind, **kwargs):
        from .delivery import child_event

        if kind == "finish" and isinstance(kwargs.get("assistant_response"), str):
            from .obligations import capture

            capture(ctx, kwargs.get("session_id", ""), kwargs["assistant_response"])
        return child_event(ctx, kind, **kwargs)

    def stopped(**kwargs):
        from .obligation_wake import stopped as cancel_obligations

        cancel_obligations(ctx, **kwargs)

    def command_started(*, surface, command, **kwargs):
        if surface == "gateway" and command == "stop":
            stopped(invalidation_reason="stop_command", **kwargs)

    from .obligations import NAME, SCHEMA, scope, tool

    if getattr(ctx, "_manager", None) is not None:
        if scope(ctx) is not None:
            ctx.register_tool(NAME, "heartbeat", SCHEMA, partial(tool, ctx))
        ctx.register_hook("agent_loop_stopped", stopped)
        ctx.register_hook("pre_command", command_started)
    ctx.register_hook("on_kanban_dispatch_tick", dispatch)
    for hook, kind in (("pre_llm_call", "start"), ("post_tool_call", "progress"), ("post_llm_call", "finish")):
        ctx.register_hook(hook, partial(child_event, kind))

    def handle(args) -> None:
        command = getattr(args, "heartbeat_command", None)
        if command == "tick":
            from . import tick

            tick.main(ctx)
        elif command == "install":
            from . import install

            print(install.install(ctx))
        elif command == "status":
            from . import install

            print(install.status())
        else:
            print("usage: hermes heartbeat tick | install | status")

    ctx.register_cli_command("heartbeat", HELP, _setup, handle)

    def slash(raw: str = "") -> str:
        from . import command

        return command.handle(ctx, raw)

    # stock Hermes skips a plugin command named like a built-in, and /heartbeat is one
    ctx.register_command("kanban-ask", slash, description="Answer a kanban heartbeat question: /kanban-ask [qid]",
                         args_hint="[qid] [action] [text]")
