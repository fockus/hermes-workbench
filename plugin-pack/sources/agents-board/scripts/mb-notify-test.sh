#!/usr/bin/env bash
# mb-notify-test.sh — the ONE sanctioned real-network path for the agents-board notifier.
#
# Sends exactly one message, "agents-board: notify test <host> <ts>", to the chat configured in
# plugins.entries.agents-board.settings.notify, only with enabled: true and a valid chat ID.
# Uses the same config validation, URL builder and 5 s timeout as the hook sender.
#
# The token is read from the process env, else from $HERMES_HOME/.env (the gateway's own file) and
# exported into this Python process only — never printed. On success the script prints the Bot API
# receipt (ok/message_id/chat.id); the token itself never appears anywhere.
#
#   mb-notify-test.sh              send one message (needs TELEGRAM_BOT_TOKEN)
#   mb-notify-test.sh --dry-run    read the config, compose the message, send nothing
#
# Exit codes: 0 sent (or dry run), 1 the Bot API call failed, 2 usage, config or token error.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

exec python3 - "$ROOT" "$@" <<'PY'
import importlib.util
import os
import socket
import sys
from datetime import datetime
from pathlib import Path

root, args = sys.argv[1], sys.argv[2:]
dry_run = False
for arg in args:
    if arg == "--dry-run":
        dry_run = True
    else:
        print("usage: mb-notify-test.sh [--dry-run]", file=sys.stderr)
        raise SystemExit(2)

home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
spec = importlib.util.spec_from_file_location(
    "agents_board_plugin", root + "/__init__.py", submodule_search_locations=[root])
package = importlib.util.module_from_spec(spec)
sys.modules["agents_board_plugin"] = package
spec.loader.exec_module(package)
notify = package.notify


def settings_notify(config_path: Path):
    """Read settings.notify or the legacy config.notify without exposing malformed values."""
    try:
        contents = config_path.read_text("utf-8")
        import yaml
        data = yaml.safe_load(contents)
    except FileNotFoundError:
        return notify.NotifyConfig()
    except Exception:  # YAML errors can quote the offending input.
        return notify.NotifyConfig(problems=("config.yaml: expected readable YAML",))

    location = "config.yaml"
    for key in ("plugins", "entries", "agents-board"):
        if not isinstance(data, dict):
            return notify.NotifyConfig(problems=(f"{location}: expected a mapping",))
        if key not in data:
            return notify.NotifyConfig()
        data = data[key]
        location = key if location == "config.yaml" else f"{location}.{key}"
    if not isinstance(data, dict):
        return notify.NotifyConfig(problems=(f"{location}: expected a mapping",))

    for key in ("settings", "config"):
        if key not in data:
            continue
        block = data[key]
        if not isinstance(block, dict):
            return notify.NotifyConfig(problems=(f"{location}.{key}: expected a mapping",))
        if "notify" in block:
            return notify.NotifyConfig.from_mapping(block["notify"])
    return notify.NotifyConfig()


def env_token() -> str:
    """TELEGRAM_BOT_TOKEN from the env, else the one line in $HERMES_HOME/.env; never printed.

    A token found in the file is exported into this process's environment only, because the
    Notifier reads the variable per send: ``env -u TELEGRAM_BOT_TOKEN`` therefore still works with
    the gateway's own .env, and the value never reaches the parent shell, a log or a file.
    """
    token = (os.environ.get(notify.TOKEN_ENV) or "").strip()
    if not token:
        env_file = home / ".env"
        try:
            lines = env_file.read_text("utf-8", errors="ignore").splitlines()
        except OSError:
            return ""
        for line in lines:
            name, _, value = line.partition("=")
            if name.strip() == notify.TOKEN_ENV:
                token = value.strip().strip('"').strip("'")
                break
    if token:
        os.environ[notify.TOKEN_ENV] = token
    return token


config_path = home / "config.yaml"
config = settings_notify(config_path)
for problem in config.problems:
    print("config: %s" % problem, file=sys.stderr)

message = package.scrub.clean(
    "agents-board: notify test %s %s" % (socket.gethostname(),
                                         datetime.now().astimezone().isoformat(timespec="seconds")),
    notify.MAX_TEXT)
print("config: %s" % config_path)
print("chat: %s | enabled: %s | events: %s" % (config.chat_id or "(unset)", config.enabled,
                                               ",".join(config.events) or "(none)"))
print("message: %s" % message)

if dry_run:
    print("dry-run: nothing sent")
    raise SystemExit(0)

if not config.can_send:
    print("notify: delivery requires valid settings, enabled: true and a valid chat_id; nothing sent",
          file=sys.stderr)
    raise SystemExit(2)

if not env_token():
    print("%s is not set (env or %s); nothing sent" % (notify.TOKEN_ENV, home / ".env"),
          file=sys.stderr)
    raise SystemExit(2)

receipt: dict = {}
ok = notify.Notifier(config).send(message, receipt)
if ok:
    print("receipt: ok: %s" % ("true" if receipt.get("ok") else "false"))
    print("receipt: message_id: %s" % receipt.get("message_id"))
    print("receipt: chat.id: %s" % receipt.get("chat_id"))
print("sent: %s" % ("ok" if ok else "FAILED (see the Notifier debug log)"))
raise SystemExit(0 if ok else 1)
PY
