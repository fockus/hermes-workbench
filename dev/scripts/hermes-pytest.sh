#!/usr/bin/env bash
# Run pytest on the live Hermes runtime: `hermes-python.sh -m pytest [args...]`.
# The runtime has no pytest and its venv must stay untouched, so the pytest pinned with hashes in
# scripts/hermes-pytest-requirements.txt is installed once with `pip --target` into a private cache
# ($HERMES_PYTEST_CACHE, default ~/.cache/hermes-plugins/pytest; a relative path is taken from the
# current directory). scripts/hermes_pytest_cache.py verifies it, repairs it under a lock and launches
# pytest from its immutable generation (first on sys.path, for this run only).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cache="${HERMES_PYTEST_CACHE:-$HOME/.cache/hermes-plugins/pytest}"
[[ "$cache" == /* ]] || cache="$PWD/$cache"

_HERMES_PYTEST_CACHE="$cache" exec bash "$here/hermes-python.sh" -m pytest ${1+"$@"}
