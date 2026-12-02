"""Seams the workflows plugin relies on (design.md § Contract), checked against the installed Hermes and
hermes-subagents: PluginContext methods, the redactor behind ``ctx.redact_text``, the subagents API and the
stock kanban functions."""

import inspect

CONTEXT = {
    "register_tool": ["name", "toolset", "schema", "handler"],
    "register_command": ["name", "handler", "description"],
    "register_cli_command": ["name", "help", "setup_fn", "handler_fn"],
    "register_hook": ["hook_name", "callback"],
    "dispatch_tool": ["tool_name", "args"],
    "post_message": ["text"],
    "ask_choice": ["question", "choices"],
    "current_cron_execution": [],
    "get_config": ["key", "default"],
    "session_cwd": [],
    "on_unload": ["callback"],
}
HOOKS = ("pre_llm_call", "on_session_start")
SUBAGENTS = {
    "spawn": ["agent_type", "prompt", "name", "background", "model", "effort", "schema", "root_task"],
    "send": ["to", "text", "sender", "session"],
    "status": ["root_task"],
    "limiter": [],
}
KANBAN = {
    "board_exists": ["board"],
    "create_board": ["slug", "name", "description"],
    "kanban_db_path": ["board"],
    "create_task": ["conn", "title", "body", "board"],
    "complete_task": ["conn", "task_id", "summary"],
    "block_task": ["conn", "task_id", "reason"],
    "add_comment": ["conn", "task_id", "author", "body"],
}


def _has(fn, names: list[str]) -> bool:
    """``fn`` takes every name in ``names`` and needs no argument outside them (a new required one is drift)."""
    if not callable(fn):
        return False
    params = [p for p in inspect.signature(fn).parameters.values() if p.name != "self"]
    required = {p.name for p in params if p.default is p.empty and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)}
    return set(names) <= {p.name for p in params} and required <= set(names)


def test_a_seam_with_a_new_required_parameter_counts_as_drift():
    def post_message(self, text, channel, *args, retries=0, **kwargs):
        return None

    assert _has(post_message, ["text", "channel"])
    assert not _has(post_message, ["text"])


def test_plugin_context_has_every_method_the_plugin_calls():
    from hermes_cli.plugins import VALID_HOOKS
    from hermes_cli.plugins_context import PluginContext

    wrong = [name for name, params in CONTEXT.items() if not _has(getattr(PluginContext, name, None), params)]
    assert wrong == []
    assert set(HOOKS) <= VALID_HOOKS


def test_stock_redactor_behind_ctx_redact_text_is_importable_without_a_context():
    from agent.redact import redact_sensitive_text

    assert _has(redact_sensitive_text, ["text", "force", "file_read", "secret_file", "redact_url_credentials"])
    assert "sk-ant-api03-" + "A" * 40 not in redact_sensitive_text("k sk-ant-api03-" + "A" * 40, force=True)


def test_subagents_api_offers_spawn_send_status_limiter():
    from subagents.api import SubagentsAPI

    wrong = [name for name, params in SUBAGENTS.items() if not _has(getattr(SubagentsAPI, name, None), params)]
    assert wrong == []
    assert "cwd" in inspect.signature(SubagentsAPI).parameters


def test_kanban_db_has_every_function_the_progress_board_uses():
    import hermes_cli.kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    wrong = [name for name, params in KANBAN.items() if not _has(getattr(kb, name, None), params)]
    assert wrong == []
    assert _has(connect, ["db_path", "board"])
