#!/usr/bin/env bash
set -euo pipefail
umask 077

# Guard against recursive sub-CLI invocation (Spec Section 1 & A02)
if [[ "${ROUNDTABLE_SUBCLI:-0}" == "1" ]]; then
  echo '{"ok":false,"error":"RECURSIVE_INVOCATION_FORBIDDEN: sub-CLIs cannot invoke invoke.sh"}' >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"

exec python3 -B -m lib.cli invoke "$@"
