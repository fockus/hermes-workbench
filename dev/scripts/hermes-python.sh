#!/usr/bin/env bash
# Run a script or `-m module` on the live Hermes runtime.
#   scripts/hermes-python.sh path/to/script.py [args...]
#   scripts/hermes-python.sh -m module [args...]
#   scripts/hermes-python.sh --print-interpreter   (resolved interpreter path, nothing run)
# The runtime command comes from `hermes --print-runtime-command`, read once per run;
# $HERMES_PYTHON replaces only its interpreter. scripts/hermes_runner.py (run with -I) validates
# that command, runs its bootstrap prelude (isolated mode, Hermes checkout on sys.path,
# `import hermes_bootstrap`), appends the repo root and $HERMES_PYTHON_EXTRA_PATH
# (os.pathsep-separated) to sys.path, then runs the target with the user arguments.
# --print-interpreter and the pytest cache (hermes-pytest.sh) start only after the runner has
# validated the command, so a malformed one prints nothing and changes no cache.
set -euo pipefail

if [[ $# -eq 0 || ( "$1" == "-m" && $# -lt 2 ) ]]; then
  echo "usage: hermes-python.sh script.py [args...] | -m module [args...]" >&2
  exit 2
fi

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# One message for every unreadable runtime command, whether this script or hermes_runner.py notices it.
unreadable="hermes-python.sh: cannot read the Hermes runtime command from 'hermes --print-runtime-command'"

# printf format that writes code point $1 as UTF-8 bytes (octal escapes)
utf8_format() {
  local cp="$1" bytes
  if (( cp < 0x80 )); then bytes=("$cp")
  elif (( cp < 0x800 )); then bytes=($((0xC0 | cp >> 6)) $((0x80 | (cp & 0x3F))))
  elif (( cp < 0x10000 )); then bytes=($((0xE0 | cp >> 12)) $((0x80 | (cp >> 6 & 0x3F))) $((0x80 | (cp & 0x3F))))
  else bytes=($((0xF0 | cp >> 18)) $((0x80 | (cp >> 12 & 0x3F))) $((0x80 | (cp >> 6 & 0x3F))) $((0x80 | (cp & 0x3F))))
  fi
  printf '\\%03o' "${bytes[@]}"
}

# Sets $decoded to the first string of the JSON array $1, decoded (every JSON escape, \uXXXX pairs
# as UTF-8). A variable, not stdout: command substitution would strip a trailing newline of the path.
decoded=""
json_first_string() {
  local s="$1" out="" cp lo ch
  local open='^\[[[:space:]]*"' hex4='^[0-9A-Fa-f]{4}' low='^\\u[dD][c-fC-F][0-9A-Fa-f]{2}'
  [[ "$s" =~ $open ]] || return 1
  s="${s:${#BASH_REMATCH[0]}}"
  while [[ -n "$s" ]]; do
    case "${s:0:1}" in
      '"') decoded="$out"; return 0 ;;
      \\) ;;
      *) out+="${s:0:1}"; s="${s:1}"; continue ;;
    esac
    case "${s:1:1}" in
      '"' | \\ | /) out+="${s:1:1}" ;;
      b) out+=$'\b' ;;
      f) out+=$'\f' ;;
      n) out+=$'\n' ;;
      r) out+=$'\r' ;;
      t) out+=$'\t' ;;
      u)
        [[ "${s:2:4}" =~ $hex4 ]] || return 1
        cp=$((16#${s:2:4})); s="${s:4}"
        if (( cp >= 0xD800 && cp <= 0xDBFF )); then
          [[ "${s:2}" =~ $low ]] || return 1
          lo=$((16#${s:4:4})); s="${s:6}"
          cp=$(( 0x10000 + ((cp - 0xD800) << 10) + lo - 0xDC00 ))
        fi
        (( cp != 0 )) || return 1  # a path holds no NUL
        # shellcheck disable=SC2059  # the format is the escape sequence built just above
        printf -v ch "$(utf8_format "$cp")"
        out+="$ch" ;;
      *) return 1 ;;
    esac
    s="${s:2}"
  done
  return 1
}

if ! runtime_json="$(hermes --print-runtime-command)"; then
  echo "hermes-python.sh: 'hermes --print-runtime-command' failed; is Hermes installed and on PATH?" >&2
  exit 1
fi
runtime_json="${runtime_json#"${runtime_json%%[![:space:]]*}"}"  # drop leading whitespace

python="${HERMES_PYTHON:-}"
if [[ -z "$python" ]] && json_first_string "$runtime_json"; then
  python="$decoded"
fi
if [[ -z "$python" ]]; then
  echo "$unreadable" >&2
  exit 1
fi

runner=("$python" -I "$here/hermes_runner.py")
if [[ "$1" == "--print-interpreter" ]]; then
  "${runner[@]}" --validate "$runtime_json"
  printf '%s\n' "$python"
  exit 0
fi

launch=("${runner[@]}" "$runtime_json" "$(dirname "$here")" "$@")
if [[ -n "${_HERMES_PYTEST_CACHE:-}" ]]; then
  # Set by hermes-pytest.sh: verify/install the pinned pytest with this same runtime snapshot, then
  # launch from its verified generation (passed to the runner as --first).
  cache="$_HERMES_PYTEST_CACHE"
  unset _HERMES_PYTEST_CACHE
  "${runner[@]}" --validate "$runtime_json"
  exec "$python" -I "$here/hermes_pytest_cache.py" "$cache" "$here/hermes-pytest-requirements.txt" -- "${launch[@]}"
fi
exec "${launch[@]}"
