"""Prompt section, on mode, exposure map and the stable codemode description (spec Task 9;
REQ-020, REQ-021, REQ-022, REQ-026). Plain Python: modes.py and sdk.py need no Hermes module."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

from cm_fakes import FakeContext

from codemode import modes, sdk

HERMES_DEFAULT_DEFER = ("image_generate", "session_search", "text_to_speech")
EXPOSURE = {"web_extract": "code", "x_search": "hidden", "web_search": "direct", "image_generate": "deferred"}


def _entry(name: str, toolset: str = "web", description: str = "") -> SimpleNamespace:
    schema = {"name": name, "description": description or "Tool %s does its one job." % name,
              "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}
    return SimpleNamespace(name=name, toolset=toolset, schema=schema, description=schema["description"])


def _defer_line(lines: list[str]) -> str:
    found = [ln for ln in lines if ln.startswith("tools.tool_search.defer:")]
    assert len(found) == 1, lines
    return found[0]


def _listed(line: str) -> list[str]:
    return [n.strip() for n in line.split("[", 1)[1].rstrip("]").split(",") if n.strip()]


def test_default_config_runs_on_mode_and_keeps_the_hermes_defer_list():
    settings = modes.read_settings(FakeContext().get_config)

    lines = modes.doctor_lines(settings, current_defer=HERMES_DEFAULT_DEFER)

    assert (settings.mode, dict(settings.exposure), settings.problems) == ("on", {}, ())
    assert modes.active_mode(settings) == "on"
    assert "mode: on" in lines
    assert _listed(_defer_line(lines)) == sorted(HERMES_DEFAULT_DEFER)
    assert any("already" in ln for ln in lines)


def test_prompt_section_says_when_code_pays_and_when_to_stay_direct():
    text = modes.prompt_section(bulk=True)

    assert "codemode" in text
    assert re.search(r"(?i)independent[^.\n]*calls[^.\n]*direct[^.\n]*ONE parallel request", text)
    assert re.search(r"(?i)\b3 or more\b[^.\n]*depend[^.\n]*bulk", text)
    assert not re.search(r"\b[4-9] or more\b", text)
    assert re.search(r"(?i)\bloops?\b", text)
    assert re.search(r"(?i)filter[^.\n]*large result", text)
    assert re.search(r"(?i)single[^.\n]{0,80}direct", text)
    assert re.search(r"(?i)loops? of writes[^.\n]*bulk\(", text)
    assert modes.prompt_section(bulk=True) == text


def test_prompt_section_without_bulk_never_names_a_missing_helper():
    text = modes.prompt_section(bulk=False)

    assert "bulk(" not in text
    assert re.search(r"(?i)single[^.\n]{0,80}direct", text)


def test_code_entry_is_deferred_in_on_mode_reported_by_doctor_and_stays_in_the_sdk(isolated_home):
    config = isolated_home / "config.yaml"
    config.write_text("model:\n  default: test\n")
    before = {p.name: p.read_bytes() for p in isolated_home.iterdir()}
    settings = modes.read_settings(FakeContext({"exposure": dict(EXPOSURE)}).get_config)

    lines = modes.doctor_lines(settings, current_defer=HERMES_DEFAULT_DEFER)
    session = sdk.build_sdk([_entry(n) for n in EXPOSURE], {})

    listed = _listed(_defer_line(lines))
    assert {"web_extract", "x_search", "image_generate"} <= set(listed)
    assert "web_search" not in listed
    assert set(HERMES_DEFAULT_DEFER) <= set(listed)
    assert any("never writes" in ln for ln in lines)
    assert "tools.web_extract" in session.all_tools and "tools.x_search" in session.all_tools
    assert {p.name: p.read_bytes() for p in isolated_home.iterdir()} == before


def test_direct_entry_takes_a_tool_off_the_current_defer_list():
    settings = modes.read_settings(FakeContext({"exposure": {"image_generate": "direct"}}).get_config)

    listed = _listed(_defer_line(modes.doctor_lines(settings, current_defer=HERMES_DEFAULT_DEFER)))

    assert "image_generate" not in listed
    assert "session_search" in listed


def test_invalid_settings_fall_back_to_on_and_name_each_problem():
    bad = FakeContext({"mode": "turbo", "exposure": {"web_extract": "secret", "read_file": "code", 7: "code"}})

    settings = modes.read_settings(bad.get_config)
    lines = modes.doctor_lines(settings, current_defer=())

    assert settings.mode == "on"
    assert dict(settings.exposure) == {"read_file": "code"}
    assert len(settings.problems) == 3
    assert all(p in lines for p in settings.problems)
    assert modes.read_settings(FakeContext({"exposure": ["web_extract"]}).get_config).problems


def test_only_mode_without_the_tool_list_hook_runs_on_and_names_the_patch_command():
    settings = modes.read_settings(FakeContext({"mode": "only"}).get_config)

    lines = modes.doctor_lines(settings, current_defer=())

    assert modes.active_mode(settings) == "on"
    assert modes.active_mode(settings, hook_present=True) == "only"
    assert any(ln.startswith("mode: on") and "hermes codemode patch" in ln for ln in lines)


def test_doctor_warns_when_codemode_is_not_kept_declared():
    settings = modes.read_settings(FakeContext().get_config)

    kept = modes.doctor_lines(settings, current_defer=())
    lost = modes.doctor_lines(settings, current_defer=(), declared=False)

    assert not any("tool_search" in ln and "warning" in ln for ln in kept)
    assert any(ln.startswith("warning:") and "tool_search" in ln for ln in lost)


def test_description_is_byte_identical_when_an_mcp_tool_arrives_mid_session():
    entries = [_entry("web_extract"), _entry("read_file", "file")]
    ctx = FakeContext()
    ctx.register_tool("codemode", "codemode", modes.tool_schema(sdk.build_sdk(entries, {}), {}), lambda a, **k: "")
    start = json.dumps(ctx.tools["codemode"]["schema"], sort_keys=True)

    entries.append(_entry("mcp_linear_new_tool", "mcp-linear"))
    grown = sdk.build_sdk(entries, {})

    assert json.dumps(ctx.tools["codemode"]["schema"], sort_keys=True) == start
    assert json.dumps(modes.tool_schema(sdk.build_sdk(entries[:2], {}), {}), sort_keys=True) == start
    assert "mcp.linear.new_tool" in grown.all_tools and "mcp.linear.new_tool" not in start


def test_description_fits_the_catalog_budget_and_takes_a_code_argument():
    entries = [_entry("cm_tool_%03d" % i, description="Tool %d. " % i + "Long words for the budget. " * 8)
               for i in range(150)]

    schema = modes.tool_schema(sdk.build_sdk(entries, {}), {"tools.cm_tool_149": 3})

    description = schema["description"]
    assert schema["name"] == "codemode"
    assert schema["parameters"]["required"] == ["code"]
    assert len(description) / sdk.CHARS_PER_TOKEN <= sdk.CATALOG_TOKENS
    assert description.index("tools.cm_tool_000") < description.index("tools.cm_tool_001")
    assert "search_tools" in description and "clarify" in description


def test_description_names_terminal_delegate_task_and_the_helpers_but_not_commands():
    description = modes.tool_schema(sdk.build_sdk([], {}, {}), {})["description"]

    assert "tools.terminal(" in description and "tools.delegate_task(" in description
    assert "commands." not in description and "not in the sandbox" not in description
    assert all(helper in description for helper in ("sh(", "edit(", "settle("))


def test_description_says_gather_return_exceptions_is_unsupported():
    description = modes.tool_schema(sdk.build_sdk([], {}, {}), {})["description"]

    assert "return_exceptions=True is not supported" in description


def test_description_names_the_importable_modules_and_how_to_list_a_folder():
    description = modes.tool_schema(sdk.build_sdk([], {}, {}), {})["description"]

    assert all(name in description for name in modes.IMPORTABLE)
    assert "json" in modes.IMPORTABLE and "glob" not in modes.IMPORTABLE
    assert re.search(r"search_files or sh\('ls'\)", description)
    assert "open(), glob and os file or env access do not exist" in description
    assert "read_file returns text with line numbers" in description


def test_description_shows_a_bulk_example_whose_verify_never_raises():
    description = modes.tool_schema(sdk.build_sdk([], {}, {}), {})["description"]

    assert "await bulk(" in description and "except Exception" in description
    assert '"applied"' in description and '"not_applied"' in description


def _example_verify(description: str):
    code = re.search(r"async def ok\(it\):\n(?:    .*\n?)+", description).group(0)
    namespace: dict = {}
    exec(code, namespace)
    return namespace["ok"], namespace


def _verdict(description: str, want: str, content: str | Exception) -> str:
    ok, namespace = _example_verify(description)

    async def read_file(path):
        if isinstance(content, Exception):
            raise content
        return {"content": content}

    namespace["tools"] = SimpleNamespace(read_file=read_file)
    return asyncio.run(ok({"path": "a.txt", "want": want}))


def test_bulk_example_verify_confirms_only_the_exact_expected_content():
    description = modes.tool_schema(sdk.build_sdk([], {}, {}), {})["description"]

    assert _verdict(description, "1|new", "1|new") == "applied"
    assert _verdict(description, "1|new", "1|renewal") == "not_applied"
    assert _verdict(description, "1|new", "1|old\n2|renewal") == "not_applied"
    assert _verdict(description, "1|new", OSError("missing")) == "not_applied"
