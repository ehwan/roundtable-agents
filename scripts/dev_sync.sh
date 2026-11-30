#!/usr/bin/env bash
set -euo pipefail

# Bootstrapping only: update the local installation in this development checkout.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
if (( $# > 1 )); then
  printf '%s\n' 'Usage: dev_sync.sh [--check | --force]' >&2
  exit 2
fi
case "${1:-}" in
  --check)
    exec ./roundtable/scripts/sync_skill.sh --check local .
    ;;
  --force|"")
    ./roundtable/scripts/sync_skill.sh local . "$@"
    printf '%s\n' 'Open a new session in your host, or run /skills reload in AGY.'
    ;;
  -h|--help)
    printf '%s\n' 'Usage: dev_sync.sh [--check | --force]'
    ;;
  *)
    printf '%s\n' 'Usage: dev_sync.sh [--check | --force]' >&2
    exit 2
    ;;
esac
