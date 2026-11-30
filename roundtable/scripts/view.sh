#!/usr/bin/env bash
set -euo pipefail

# Pure read-only viewer for saved roundtable sessions and reports.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"

exec python3 -B -m lib.cli view "$@"
