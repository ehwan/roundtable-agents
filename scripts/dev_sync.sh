#!/usr/bin/env bash
set -euo pipefail

# Bootstrapping only: rebuild ~/.local/bin/roundtable and sync thin skills from this checkout.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
if (( $# > 1 )); then
  printf '%s\n' 'Usage: dev_sync.sh [--check | --force]' >&2
  exit 2
fi
case "${1:-}" in
  --check|--force|"") ;;
  -h|--help)
    printf '%s\n' 'Usage: dev_sync.sh [--check | --force]'
    exit 0
    ;;
  *)
    printf '%s\n' 'Usage: dev_sync.sh [--check | --force]' >&2
    exit 2
    ;;
esac

if ! python3 -I -B -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
  printf '%s\n' 'Python 3.10+ is required.' >&2
  exit 1
fi

python3 -I -B "$REPO_ROOT/roundtable/scripts/roundtable_main.py" install "$@"
if [[ "${1:-}" != --check ]]; then
  printf '%s\n' 'Open a new session in your host, or run /skills reload in AGY.'
fi
