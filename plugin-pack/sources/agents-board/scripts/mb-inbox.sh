#!/usr/bin/env bash
# mb-inbox.sh — peer messages for agents, usable without the Hermes runtime.
#
# Same file format as the agents_msg tool: one append-only record per message in
# <HERMES_HOME>/.memory-bank/agents/inbox/<key>.md. The key is the recipient's session id: an id is
# resolved through board.json exactly like agents_msg (an agent id resolves to its entry's session
# id, an unknown id is used verbatim).
#
#   mb-inbox.sh send <agent_id> <text> [--urgent]
#                                               append one message (scrubbed, clipped to 500 chars);
#                                               --urgent also sends the owner a notify copy through
#                                               the gateway's settings.notify (its own 20/h bucket,
#                                               quiet hours do not apply; disabled notify -> honest
#                                               "urgent copy skipped: notify_disabled", exit 0)
#   mb-inbox.sh read <agent_id> [--clear-read]  print unread messages and a position token on stderr;
#                                               --clear-read consumes the printed batch immediately
#   mb-inbox.sh confirm <token>                acknowledge just the batch named by the token
#
# Exit codes: 0 ok, 2 usage error (argparse) or a reserved "san-" id.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

exec python3 - "$ROOT" "$@" <<'PY'
import importlib.util
import sys

root = sys.argv[1]
spec = importlib.util.spec_from_file_location(
    "agents_board_plugin", root + "/__init__.py", submodule_search_locations=[root])
package = importlib.util.module_from_spec(spec)
sys.modules["agents_board_plugin"] = package
spec.loader.exec_module(package)
# The real Board: the same board.json agents_msg resolves through, never a second implementation.
board = package.registry.Board(package.inbox.default_root())
raise SystemExit(package.inbox.main(sys.argv[2:], board=board))
PY
