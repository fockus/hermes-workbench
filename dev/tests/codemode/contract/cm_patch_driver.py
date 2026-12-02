"""Runs in a fresh Hermes interpreter (``scripts/hermes-python.sh``) for the REQ-023/REQ-036 checkers.

argv[1] is a JSON object: ``home`` (HERMES_HOME), ``user_home`` (HOME), ``modules`` ({module name: patched file in the
temporary copy}), ``settings`` (codemode plugin settings), ``target`` (tool name) and ``filter``
(register a foreign per-session filter hiding ``target`` from session S-A). The patched modules are
served from the copy; everything else comes from the installed Hermes, which is never modified.
Prints one line ``CM_DRIVER_JSON=<json>``.
"""

import importlib.abc
import importlib.util
import json
import os
import sys

args = json.loads(sys.argv[1])
os.environ["HERMES_HOME"] = args["home"]
os.environ["HOME"] = args["user_home"]  # bench()'s private HOME, set only now that the bootstrap is done


class PatchedFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name in args["modules"]:
            return importlib.util.spec_from_file_location(name, args["modules"][name])
        return None


sys.meta_path.insert(0, PatchedFinder())


class Ctx:
    plugin_id, profile_name = "codemode", "default"

    def __init__(self, settings):
        self.settings = settings

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None, is_async=False,
                      description="", emoji="", override=False):
        from tools.registry import registry

        registry.register(name=name, toolset=toolset, schema=schema, handler=handler, check_fn=check_fn,
                          is_async=is_async, description=description)
        return name  # stock returns a registration handle; None means refused

    def __getattr__(self, name):
        if name.startswith("register_") or name in ("inject_message", "post_message", "on_unload"):
            return lambda *a, **k: None
        raise AttributeError(name)


def names(defs):
    return [d["function"]["name"] for d in defs]


out = {}
try:
    import model_tools
    from tools.registry import registry

    import codemode

    codemode.register(Ctx(args["settings"]))
    state = {"hide": True}
    if args["filter"]:
        def hide(session_id, tools):
            if session_id == "S-A" and state["hide"]:
                return [t for t in tools if t["function"]["name"] != args["target"]]
            return tools

        codemode.register_tool_filter(hide)
    out["base"] = names(registry.get_definitions({e.name for e in registry.get_all_entries()}, quiet=True))
    defs = model_tools.get_tool_definitions
    out["list_a"] = names(defs(quiet_mode=True, session_id="S-A"))
    state["hide"] = False
    out["list_a_again"] = names(defs(quiet_mode=True, session_id="S-A"))
    out["list_b"] = names(defs(quiet_mode=True, session_id="S-B"))
    out["catalog_a"] = names(defs(quiet_mode=True, skip_tool_search_assembly=True, session_id="S-A"))
    out["catalog_b"] = names(defs(quiet_mode=True, skip_tool_search_assembly=True, session_id="S-B"))
    out["search_a"] = str(model_tools.handle_function_call("tool_search", {"query": args["target"]}, session_id="S-A"))
except Exception as exc:  # reported to the probe, which names the failing step
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print("CM_DRIVER_JSON=" + json.dumps(out))
