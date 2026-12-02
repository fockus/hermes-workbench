"""Result shaping edge cases from Astra review round 1 (REQ-014, REQ-015, REQ-032).

Real Hermes redaction and token estimator, the real compaction spill module in the isolated home.
The credential fixtures are harmless made-up strings shaped like the secrets Hermes masks.
"""

import json
from pathlib import Path

SECRET = "Zq8vN3pLw7Rt2Kx9"
MULTILINE = "host=db\nDB_PASSWORD=%s\nport=5432" % SECRET
STRUCTURED = {"password": SECRET, "url": "https://u:%s@h/x?token=%s" % (SECRET, SECRET)}


def shaped(**fields):
    from codemode.repl import RunOutcome
    from codemode.result import shape

    return json.loads(shape(RunOutcome(**fields), fields.pop("session", "cm-rs")).to_json())


def spilled(wire):
    return "".join(Path(p).read_text() for p in wire["spill_paths"])


def test_secrets_in_returned_strings_are_masked_before_json_encoding_in_preview_and_spill(hermes):
    small = shaped(value={"cfg": MULTILINE, **STRUCTURED})
    padding = {"k%d" % i: "v" * 1000 for i in range(60)}
    big = shaped(value={"cfg": MULTILINE, **padding, "tail": STRUCTURED})
    logs = shaped(value=None, logs=json.dumps(STRUCTURED) + "\n" + MULTILINE + "\n" + "w" * 9000)

    assert SECRET not in small["result_json"]
    assert big["spill_paths"] and SECRET not in big["result_json"] and SECRET not in spilled(big)
    assert logs["spill_paths"] and SECRET not in logs["logs"] and SECRET not in spilled(logs)


def test_a_tuple_keyed_result_keeps_its_envelope_logs_and_started_calls(hermes):
    wire = shaped(value={(1, 2): "pair", "plain": [1, 2]}, logs="printed-77\n", calls=["tools.cm_echo"])

    assert wire["error"] is None and "pair" in wire["result_json"] and "plain" in wire["result_json"]
    assert "printed-77" in wire["logs"] and wire["metrics"].startswith("calls 1 ")


def hermes_tokens(text):
    from agent.model_metadata import estimate_tokens_rough

    return estimate_tokens_rough(text)


def test_a_multilingual_log_and_result_fit_their_token_budgets_by_hermess_estimate(hermes):
    from codemode.result import LOG_TOKENS, RESULT_TOKENS

    log = "日志行" * 2000 + "\nEND-OF-LOG\n"  # 6000 CJK characters: 6000 tokens by Hermes's estimate
    wire = shaped(value=["数据" * 6000, "Привет мир " * 1500], logs=log)

    assert hermes_tokens(wire["logs"]) <= LOG_TOKENS and wire["logs"].rstrip().endswith("END-OF-LOG")
    assert hermes_tokens(wire["result_json"]) <= RESULT_TOKENS and len(wire["spill_paths"]) == 2


def test_the_sdk_catalog_fits_its_budget_by_hermess_estimate(hermes):
    from types import SimpleNamespace

    from codemode import modes, sdk

    entries = [SimpleNamespace(name="cm_cjk_%03d" % i, toolset="cm-fake",
                               schema={"description": "读取和写入记录的工具" * 12, "parameters": {}})
               for i in range(200)]
    description = modes.tool_schema(sdk.build_sdk(entries, {}, {}), {})["description"]

    assert hermes_tokens(description) <= sdk.CATALOG_TOKENS and "more: search_tools" in description


def test_the_started_calls_survive_hermess_error_field_cap(hermes):
    from codemode.repl import RunOutcome
    from codemode.result import shape
    from tools.registry import registry

    outcome = RunOutcome(error="ValueError: " + "x" * 7000, calls=["tools.cm_echo", "tools.cm_echo", "mcp.gh.runs"])
    registry.register(name="cm_shaped_result", toolset="cm-fake", handler=lambda a, **k: shape(outcome, "cm-cap").to_json(),
                      schema={"name": "cm_shaped_result", "description": "x", "parameters": {"type": "object",
                                                                                            "properties": {}}})
    try:
        wire = json.loads(registry.dispatch("cm_shaped_result", {}))
    finally:
        registry.deregister("cm_shaped_result")

    assert wire["error"].rstrip().endswith("nested calls started (3): tools.cm_echo x2, mcp.gh.runs")
    assert wire["error"].startswith("ValueError: xxx")


def test_a_redacted_result_stays_valid_json_and_keeps_its_unrelated_fields(hermes):
    small = shaped(value={"cfg": MULTILINE, **STRUCTURED})
    value = json.loads(small["result_json"])

    assert SECRET not in small["result_json"]
    assert value["cfg"].startswith("host=db\nDB_PASSWORD=") and value["cfg"].endswith("\nport=5432")
    assert value["password"] != SECRET and value["url"].startswith("https://")


def test_an_overflowing_result_is_a_valid_json_preview_and_a_valid_json_spill(hermes):
    padding = {"k%d" % i: "v" * 1000 for i in range(60)}
    big = shaped(value={"cfg": MULTILINE, **padding, "tail": STRUCTURED})
    preview = json.loads(big["result_json"])["codemode_preview"]
    [path] = big["spill_paths"]
    full = json.loads(Path(path).read_text())

    assert preview["head"].startswith('{"cfg": ') and preview["omitted_chars"] > 0 and path in preview["full_text"]
    assert full["cfg"].endswith("\nport=5432") and full["k59"] == "v" * 1000
    assert SECRET not in big["result_json"] and SECRET not in Path(path).read_text()


def test_keys_that_normalise_alike_keep_every_entry(hermes):
    wire = shaped(value={(1, 2): "tuple", "(1, 2)": "text"})

    assert sorted(v for _, v in json.loads(wire["result_json"])) == ["text", "tuple"]


def test_a_credential_field_holding_a_list_or_dict_is_masked_whole(hermes):
    wire = shaped(value={"headers": {"Authorization": ["Bearer " + SECRET], "Accept": ["text/plain"]},
                         "credentials": {"user": "me", "pin": SECRET}, "token": None,
                         "proxy": {"Authorization": "Bearer zq81Lmw0pXa77rTq2bnV9cKd"},
                         "pricing": {"input_cost_per_token": 0.000003, "output_cost_per_token": 0.000015}})
    value = json.loads(wire["result_json"])

    assert SECRET not in wire["result_json"] and "zq81Lmw0pXa77rTq2bnV9cKd" not in wire["result_json"]
    assert value["headers"] == {"Authorization": "***", "Accept": ["text/plain"]}
    assert value["proxy"] == {"Authorization": "***"}
    assert value["pricing"] == {"input_cost_per_token": 0.000003, "output_cost_per_token": 0.000015}
    assert value["credentials"] == "***" and value["token"] is None


def test_a_secret_in_a_refusal_reason_is_masked_in_the_error(hermes):
    """CM1 review F1: the not-run summary rides after the scrubbed error text, so it is scrubbed too."""
    wire = shaped(error="RuntimeError: boom", refused=["tools.terminal refused: echo API_KEY=%s" % SECRET])

    assert SECRET not in wire["error"] and "***" in wire["error"]
