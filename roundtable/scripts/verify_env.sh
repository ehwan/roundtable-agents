#!/usr/bin/env bash
set -euo pipefail

# Verify the local environment, CLI availability, supported flags, and skill paths (Spec Section 9).
# Never reads or prints credential files, tokens, or API keys.

CHECK_AUTH=1
RUN_SMOKE=0
HOST=""
REPO_ARG=""
SELECTION=()
usage() {
  echo "Usage: verify_env.sh [--host agy|codex|claude] [--participants LIST] [--repo PATH] [--no-auth] [--smoke]"
}
while (( $# )); do
  case "$1" in
    --no-auth) CHECK_AUTH=0 ;;
    --smoke) RUN_SMOKE=1 ;;
    --host|--participants|--repo)
      if (( $# < 2 )) || [[ -z "$2" ]]; then usage >&2; exit 2; fi
      if [[ "$1" == --host ]]; then HOST="$2"
      elif [[ "$1" == --repo ]]; then REPO_ARG="$2"
      else SELECTION=("$2"); fi
      shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

if [[ "${ROUNDTABLE_SUBCLI:-0}" == 1 ]]; then
  echo "RECURSIVE_INVOCATION_FORBIDDEN: CLI checks are for the interactive host" >&2
  exit 1
fi

if ! python3 -IB -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
  echo "[MISS] Python 3.10+ is required. Ensure python3 on PATH runs Python 3.10 or later." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
export PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
# Bash 3.2 with nounset treats an empty array as unset.
CONFIG="$(python3 -B - "$HOST" "$REPO_ARG" ${SELECTION[@]+"${SELECTION[@]}"} <<'PY'
import os
import sys
from lib.config import get_user_config_path, validate_configured_state_root
from lib.constants import get_state_root, resolve_participants
from lib.git_ops import is_git_repo, resolve_repo_root

try:
    host = sys.argv[1] or None
    repo_arg = sys.argv[2] or None
    selection = sys.argv[3:]
    participants = resolve_participants(host, *selection)
    if repo_arg:
        resolved_repo = resolve_repo_root(repo_arg)
        validate_configured_state_root(resolved_repo)
        state_root = get_state_root(resolved_repo)
    else:
        cwd_root = resolve_repo_root(os.getcwd())
        target_repo = cwd_root if is_git_repo(cwd_root) else None
        validate_configured_state_root(target_repo)
        state_root = get_state_root(target_repo)
    print(" ".join(participants))
    print(state_root)
    print(get_user_config_path())
except ValueError as exc:
    sys.exit(str(exc))
PY
)"
IFS=$'\n' read -r -d '' SELECTED_LINE STATE_DIR USER_CONFIG_PATH <<<"${CONFIG}"$'\0' || true
read -r -a SELECTED <<< "${SELECTED_LINE}"
selected() {
  [[ " ${SELECTED[*]} " == *" $1 "* ]]
}

SUB_CLIS=()
for cli in "${SELECTED[@]}"; do
  if [[ "$cli" != "$HOST" ]]; then SUB_CLIS+=("$cli"); fi
done

echo "=== Roundtable Environment Check ==="
echo "Skill directory : ${SKILL_DIR}"
echo "State directory : ${STATE_DIR}"
echo "User config     : ${USER_CONFIG_PATH}"
echo "Host / participants: ${HOST:-unspecified} / ${SELECTED[*]}"
echo "Kernel          : $(uname -srm)"
echo ""

find_broken_symlink_on_path() {
  local name="$1"
  local IFS=':'
  local dir candidate
  for dir in $PATH; do
    [[ -n "$dir" ]] || continue
    candidate="${dir%/}/${name}"
    if [[ -L "$candidate" && ! -e "$candidate" ]]; then
      printf '%s -> %s\n' "$candidate" "$(readlink "$candidate" 2>/dev/null || echo unknown)"
      return 0
    fi
  done
  return 1
}

echo "--- Required Tools ---"
for bin in "${SELECTED[@]}" git bash python3; do
  if path="$(command -v "$bin" 2>/dev/null)"; then
    printf "  [OK]   %-10s -> %s\n" "$bin" "$path"
  elif broken="$(find_broken_symlink_on_path "$bin")"; then
    printf "  [MISS] %-10s -> broken symlink (%s; target unreachable, host sandbox may hide it)\n" "$bin" "$broken"
  else
    printf "  [MISS] %-10s -> not found on PATH\n" "$bin"
  fi
done
echo ""

echo "--- Versions ---"
command -v bash >/dev/null 2>&1 && echo "  bash    : $(bash --version | head -n 1)"
command -v git >/dev/null 2>&1 && echo "  git     : $(git --version)"
command -v python3 >/dev/null 2>&1 && echo "  python3 : $(python3 --version)"
for cli in "${SELECTED[@]}"; do
  if command -v "$cli" >/dev/null 2>&1; then
    printf '  %-8s: %s\n' "$cli" "$("$cli" --version 2>/dev/null | head -n 1 || echo unknown)"
  fi
done
echo ""

echo "--- CLI Capability Checks ---"
if selected agy && command -v agy >/dev/null 2>&1; then
  AGY_HELP="$(agy --help 2>&1 || true)"
  for flag in "--print" "--input-format" "--output-format" "--json-schema" "--conversation" "--mode" "--model" "--effort" "--sandbox" "--settings" "--disable-slash-commands"; do
    if grep -q -- "$flag" <<<"$AGY_HELP"; then
      echo "  [OK]   agy supports $flag"
    else
      echo "  [WARN] agy missing expected flag $flag"
    fi
  done
fi

if selected codex && command -v codex >/dev/null 2>&1; then
  if codex exec -s read-only -C /tmp resume --help >/dev/null 2>&1; then
    echo "  [OK]   codex exec -s read-only -C <dir> resume supported"
  else
    echo "  [WARN] codex exec resume flag ordering check failed; inspect 'codex exec --help'"
  fi
fi

if selected claude && command -v claude >/dev/null 2>&1; then
  CLAUDE_HELP="$(claude --help 2>/dev/null || true)"
  for flag in "--print" "--output-format" "--resume" "--json-schema" "--restricted" "--tools" "--disallowedTools" "--permission-mode" "--permission-prompts" "--strict-mcp-config" "--disable-slash-commands"; do
    if grep -q -- "$flag" <<<"$CLAUDE_HELP"; then
      echo "  [OK]   claude supports $flag"
    else
      echo "  [WARN] claude missing expected flag $flag"
    fi
  done
fi
echo ""

echo "--- Persistence & Environment Guards ---"
if selected claude; then
  if [[ -n "${CLAUDE_CODE_SKIP_PROMPT_HISTORY:-}" ]]; then
    echo "  [WARN] CLAUDE_CODE_SKIP_PROMPT_HISTORY is set; Claude session persistence may be affected"
  else
    echo "  [OK]   CLAUDE_CODE_SKIP_PROMPT_HISTORY is unset"
  fi
fi
python3 -B - "$STATE_DIR" "${SUB_CLIS[@]}" <<'PY'
import os
import sys
import tempfile
from pathlib import Path


def check(label, path):
    path = Path(path).expanduser()
    parent = path
    while not parent.exists():
        parent = parent.parent
    try:
        with tempfile.TemporaryFile(dir=parent):
            pass
    except OSError as exc:
        print(f"  [WARN] {label}: {path} is not writable ({exc.strerror})")
    else:
        print(f"  [OK]   {label}: {path} (write probe in {parent})")


check("Roundtable state", sys.argv[1])
state_dirs = {
    "agy": (None, "~/.gemini/antigravity-cli"),
    "codex": ("CODEX_HOME", "~/.codex"),
    "claude": ("CLAUDE_CONFIG_DIR", "~/.claude"),
}
for cli in sys.argv[2:]:
    env_var, default = state_dirs[cli]
    check(f"{cli} state", (os.environ.get(env_var) if env_var else None) or default)
PY
case "$HOST" in
  agy)
    echo "  [HINT] AGY terminal sandbox hides home paths (such as ~/.codex, ~/.claude, ~/.local/share/claude) and blocks outbound network."
    echo "  [HINT] Project-local .roundtable-tmp works inside the sandbox for Roundtable state, while invoking sub-CLIs needs host binary/state access and outbound network."
    echo "  [HINT] Use AGY's Request Review preset (or allow the required paths and API domains) when running sub-CLIs, and avoid BypassSandbox when blocked by policy hooks." ;;
  codex)
    echo "  [HINT] Codex host needs writable state/worktree and child CLI state (such as ~/.gemini/antigravity-cli, ~/.claude), plus outbound network for sub-CLIs."
    echo "  [HINT] workspace-write protects .git. Use an approved execution path for worktree metadata changes."
    echo "  [HINT] Run long calls in the background with status polling so the shell tool can return early."
    if [[ "${CODEX_SANDBOX_NETWORK_DISABLED:-}" == 1 ]]; then
      echo "  [WARN] Codex reports restricted network access for this shell."
    fi ;;
  claude)
    echo "  [HINT] Allow Roundtable and child CLI state (such as ~/.gemini/antigravity-cli, ~/.codex) and network in the Claude Code sandbox."
    echo "  [HINT] Use Bash background execution with status polling or allow enough time for the call and finalization." ;;
esac
echo ""

echo "--- Skill Discovery Paths ---"
SKILL_PATHS=()
if selected agy; then
  SKILL_PATHS+=("$HOME/.gemini/config/skills" "$HOME/.gemini/antigravity-cli/skills" "$HOME/.gemini/skills")
fi
if selected agy || selected codex; then SKILL_PATHS+=("$PWD/.agents/skills"); fi
if selected codex; then SKILL_PATHS+=("$HOME/.agents/skills"); fi
if selected claude; then SKILL_PATHS+=("$HOME/.claude/skills" "$PWD/.claude/skills"); fi
for directory in "${SKILL_PATHS[@]}"; do
  p="$directory/roundtable/SKILL.md"
  if [[ -f "$p" ]]; then
    echo "  [FOUND] $p"
  else
    echo "  [NONE]  $p"
  fi
done
echo ""

if [[ "$CHECK_AUTH" -eq 1 ]]; then
  echo "--- Auth Status (Non-Secret) ---"
  if selected agy && command -v agy >/dev/null 2>&1; then
    echo "  [INFO] agy auth: uses cached local login (use --smoke to verify headless auth)"
  fi
  if selected codex && command -v codex >/dev/null 2>&1; then
    if codex login status >/dev/null 2>&1; then
      echo "  [OK]   codex login status: logged in"
    else
      echo "  [WARN] codex login status: not logged in or unavailable"
    fi
  fi
  if selected claude && command -v claude >/dev/null 2>&1; then
    if claude auth status >/dev/null 2>&1; then
      echo "  [OK]   claude auth status: logged in"
    else
      echo "  [WARN] claude auth status: not logged in or unavailable"
    fi
  fi
fi

if [[ "$RUN_SMOKE" -eq 1 ]]; then
  echo ""
  echo "--- Live CLI Schema Smoke Check ---"
  python3 -B - "${SUB_CLIS[@]}" <<'PY'
import subprocess
import sys
import tempfile
from lib.cli_runner import run_sub_cli

prompt = (
    "SMOKE CHECK: Return a minimal valid RoundtableSpeechAct JSON object with "
    'type="PASS", summary="smoke ok", content="smoke ok", target=null, reply_to=null, '
    "evidence=[], block_reason=null, unblock_condition=null, requested_action=null, "
    "knowledge_updates=[], review=null, decision=null. Do not read any files."
)
failed = 0
with tempfile.TemporaryDirectory(prefix="rt-smoke-") as tmp:
    subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
    for cli in sys.argv[1:]:
        res = run_sub_cli(
            participant=cli,
            repo_root=tmp,
            mode="read-only",
            prompt_text=prompt,
            timeout_seconds=60,
        )
        if res.get("ok"):
            print(f"  [OK]   {cli} smoke passed (session={res.get('native_session_id')}, elapsed={res.get('elapsed_seconds')}s)")
        else:
            failed += 1
            print(f"  [FAIL] {cli} smoke failed ({res.get('error_type')}): {res.get('error_message')}")
sys.exit(1 if failed else 0)
PY
fi
