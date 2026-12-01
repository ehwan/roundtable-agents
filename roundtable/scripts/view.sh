#!/usr/bin/env bash
set -euo pipefail

# Pure read-only viewer for saved roundtable sessions and reports.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1

exec python3 -I -B "${SCRIPT_DIR}/roundtable_main.py" view "$@"
