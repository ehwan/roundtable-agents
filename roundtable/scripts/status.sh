#!/usr/bin/env bash
set -euo pipefail

# Pure read-only status viewer. With no ID, selects a session for the current repository.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"

exec python3 -B -m lib.cli status "$@"
