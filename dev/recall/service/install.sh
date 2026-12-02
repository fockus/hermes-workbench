#!/usr/bin/env bash
# Install the hermes-recall service as a macOS launch agent (spec Task 6).
#   recall/service/install.sh [--port N] [--model NAME] [--dry-run]
# Resolves the Hermes runtime interpreter now (scripts/hermes-python.sh --print-interpreter), refuses
# when numpy, onnxruntime or tokenizers is missing from it, fills ai.hermes.recall.plist with plistlib
# (render_plist.py) and, unless --dry-run (print the plist, write nothing), writes
# ~/Library/LaunchAgents/ai.hermes.recall.plist and restarts it with launchctl bootout + bootstrap.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
label="ai.hermes.recall"
port=8765
model=pplx-v1  # the bake-off winner (AGR-098); server.py's own default stays frida
dry_run=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      if ! [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] || (( $2 < 1 || $2 > 65535 )); then
        echo "install.sh: --port needs 1..65535" >&2
        exit 2
      fi
      port="$2"; shift 2 ;;
    --model)
      if ! [[ $# -ge 2 && "$2" =~ ^[a-z0-9][a-z0-9._-]*$ ]]; then
        echo "install.sh: --model needs a name matching ^[a-z0-9][a-z0-9._-]*$" >&2
        exit 2
      fi
      model="$2"; shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    *) echo "usage: install.sh [--port N] [--model NAME] [--dry-run]" >&2; exit 2 ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  cat >&2 <<NOTE
install.sh: the recall launch agent is for macOS (launchd) only.
On Windows, register a Scheduled Task that starts the service at logon instead, for example:
  schtasks /Create /SC ONLOGON /TN hermes-recall /TR "bash $repo/scripts/hermes-python.sh -m hermes_recall.server --port $port"
with HERMES_PYTHON_EXTRA_PATH=$repo/recall in the task's environment.
NOTE
  exit 1
fi

python="$(bash "$repo/scripts/hermes-python.sh" --print-interpreter)"
# The packages live in the runtime's environment (its bootstrap), so the check runs through the runner.
if ! report="$(HERMES_PYTHON="$python" HERMES_PYTHON_EXTRA_PATH="$repo/recall" \
               bash "$repo/scripts/hermes-python.sh" -m hermes_recall.server --check 2>&1)"; then
  echo "install.sh: the Hermes runtime ($python) cannot run the service; nothing installed:" >&2
  echo "$report" >&2
  exit 1
fi

hermes_home="${HERMES_HOME:-$HOME/.hermes}"
hermes_bin="$(dirname "$(command -v hermes)")"
render=("$python" -I "$here/render_plist.py" "$here/$label.plist")
values=("REPO=$repo" "PORT=$port" "MODEL=$model" "HERMES_PYTHON=$python" "HERMES_HOME=$hermes_home"
        "PATH=$hermes_bin:/usr/bin:/bin:/usr/sbin:/sbin")

if (( dry_run )); then
  "${render[@]}" - "${values[@]}"
  exit 0
fi

agents="$HOME/Library/LaunchAgents"
mkdir -p "$agents" "$hermes_home/recall/logs"
"${render[@]}" "$agents/$label.plist" "${values[@]}"
launchctl bootout "gui/$UID/$label" 2>/dev/null || true
# bootout returns before the old process is gone, and bootstrap fails until it is
for attempt in {1..15}; do
  launchctl bootstrap "gui/$UID" "$agents/$label.plist" 2>/dev/null && break
  (( attempt < 15 )) || { echo "install.sh: launchctl could not start $label" >&2; exit 1; }
  sleep 2
done
echo "install.sh: $label installed on 127.0.0.1:$port ($agents/$label.plist)" >&2
