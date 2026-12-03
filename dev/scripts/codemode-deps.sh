#!/usr/bin/env bash
# Install the locked pydantic-monty wheels for one interpreter into codemode/.deps/cp<XY>.
#   scripts/codemode-deps.sh python   (the `python3` on PATH, e.g. the test interpreter)
#   scripts/codemode-deps.sh hermes   (the live Hermes runtime interpreter; the Hermes venv is not touched)
# pip runs with --target, --require-hashes, --no-deps and --only-binary :all: against
# codemode/requirements.lock (codemode/deps.py). An already complete folder is left as it is.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
case "${1:-}" in
  python) python="$(command -v python3)" ;;
  hermes) python="$(bash "$repo_root/scripts/hermes-python.sh" --print-interpreter)" ;;
  *)
    echo "usage: codemode-deps.sh python|hermes" >&2
    exit 2
    ;;
esac

# -I keeps the user's site-packages and the cwd out; the repo root is added for codemode.deps only.
run_deps() {
  "$python" -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from codemode.deps import main; raise SystemExit(main(sys.argv[2:]))' "$repo_root" "$@"
}

if run_deps >/dev/null; then
  run_deps
else
  run_deps install
fi
