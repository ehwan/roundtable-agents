#!/bin/bash -p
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

# Resolve the first interpreter without starting a command from the target's PATH.
canonical_tool() {
  local path="$1" dir leaf link hop
  for ((hop = 0; hop < 40; hop++)); do
    dir="$(cd -P -- "${path%/*}/" && pwd -P)" || return 1
    leaf="${path##*/}"
    path="${dir%/}/$leaf"
    if [[ ! -L "$path" ]]; then
      [[ -f "$path" && -x "$path" ]] || return 1
      printf '%s\n' "$path"
      return 0
    fi
    link="$(/usr/bin/readlink "$path")" || return 1
    case "$link" in
      /*) path="$link" ;;
      *) path="${dir%/}/$link" ;;
    esac
  done
  return 1
}

git_boundary() {
  local dir
  dir="$(cd -P -- "$1" && pwd -P)" || return 1
  local initial="$dir"
  while [[ "$dir" != / ]]; do
    if [[ -e "$dir/.git" || -L "$dir/.git" ]]; then
      printf '%s\n' "$dir"
      return 0
    fi
    dir="${dir%/*}"
    dir="${dir:-/}"
  done
  printf '%s\n' "$initial"
}

TARGET_BOOTSTRAP_BOUNDARY="$(git_boundary "${REPO_ARG:-.}")"
CWD_BOOTSTRAP_BOUNDARY="$(git_boundary .)"
BOOTSTRAP_PYTHON=""
for candidate in /usr/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if ! resolved="$(canonical_tool "$candidate" 2>/dev/null)"; then
    continue
  fi
  case "$resolved/" in
    "${TARGET_BOOTSTRAP_BOUNDARY%/}/"* | "${CWD_BOOTSTRAP_BOUNDARY%/}/"*) continue ;;
  esac
  if "$resolved" -I -B -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    BOOTSTRAP_PYTHON="$resolved"
    break
  fi
done
if [[ -z "$BOOTSTRAP_PYTHON" ]]; then
  echo "[MISS] Python 3.10+ is required. Install it in /usr/bin, /usr/local/bin, or /opt/homebrew/bin." >&2
  exit 1
fi

SCRIPT_FILE="${BASH_SOURCE[0]}"
case "$SCRIPT_FILE" in
  */*) SCRIPT_DIR="$(cd -P -- "${SCRIPT_FILE%/*}" && pwd -P)" ;;
  *) SCRIPT_DIR="$(pwd -P)" ;;
esac
SKILL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
# Bash 3.2 with nounset treats an empty array as unset.
CONFIG="$("$BOOTSTRAP_PYTHON" -I -B - "$SCRIPT_DIR" "$HOST" "$REPO_ARG" ${SELECTION[@]+"${SELECTION[@]}"} <<'PY'
import os
import sys
sys.path.insert(0, os.path.realpath(sys.argv[1]))
from roundtable_rt.cli_runner import resolve_cli_binary
from roundtable_rt.config import get_user_config_path, validate_configured_state_root
from roundtable_rt.constants import get_state_root, resolve_participants
from roundtable_rt.git_ops import _nearest_git_boundary, is_git_repo, resolve_repo_root
from roundtable_rt.security import resolve_safe_executable

try:
    host = sys.argv[2] or None
    repo_arg = sys.argv[3] or None
    selection = sys.argv[4:]
    participants = resolve_participants(host, *selection)
    if repo_arg:
        resolved_repo = resolve_repo_root(repo_arg)
        validate_configured_state_root(resolved_repo)
        state_root = get_state_root(resolved_repo)
        boundary = resolved_repo
    else:
        cwd_boundary = _nearest_git_boundary(os.getcwd())
        cwd_root = resolve_repo_root(cwd_boundary)
        target_repo = cwd_root if is_git_repo(cwd_root) else None
        validate_configured_state_root(target_repo)
        state_root = get_state_root(target_repo)
        boundary = target_repo or cwd_boundary
    print(" ".join(participants))
    print(state_root)
    print(get_user_config_path())
    print(boundary)
    for name in ("agy", "codex", "claude", "git", "bash", "python3"):
        try:
            if name in ("agy", "codex", "claude"):
                resolved = resolve_cli_binary(name, repo_root=boundary) or ""
            elif name == "python3":
                resolved = sys.executable
            else:
                resolved = resolve_safe_executable(name, repo_root=boundary) or ""
            status = "OK" if resolved else "MISS"
            detail = resolved
        except (PermissionError, ValueError) as exc:
            status = "UNSAFE"
            detail = str(exc)
        print(f"{name}\t{status}\t{detail}")
except (ValueError, PermissionError) as exc:
    sys.exit(str(exc))
PY
)"
MAP_LINES=()
while IFS= read -r line; do
  MAP_LINES+=("$line")
done <<<"${CONFIG}"
SELECTED_LINE="${MAP_LINES[0]}"
STATE_DIR="${MAP_LINES[1]}"
USER_CONFIG_PATH="${MAP_LINES[2]}"
TARGET_BOUNDARY="${MAP_LINES[3]}"
read -r -a SELECTED <<< "${SELECTED_LINE}"

SAFE_AGY="" SAFE_CODEX="" SAFE_CLAUDE="" SAFE_GIT="" SAFE_BASH="" SAFE_PYTHON3=""
UNSAFE_AGY="" UNSAFE_CODEX="" UNSAFE_CLAUDE="" UNSAFE_GIT="" UNSAFE_BASH="" UNSAFE_PYTHON3=""
for ((i = 4; i < ${#MAP_LINES[@]}; i++)); do
  IFS=$'\t' read -r bname bstatus bdetail <<<"${MAP_LINES[$i]}"
  case "$bname:$bstatus" in
    agy:OK) SAFE_AGY="$bdetail" ;;
    agy:UNSAFE) UNSAFE_AGY="$bdetail" ;;
    codex:OK) SAFE_CODEX="$bdetail" ;;
    codex:UNSAFE) UNSAFE_CODEX="$bdetail" ;;
    claude:OK) SAFE_CLAUDE="$bdetail" ;;
    claude:UNSAFE) UNSAFE_CLAUDE="$bdetail" ;;
    git:OK) SAFE_GIT="$bdetail" ;;
    git:UNSAFE) UNSAFE_GIT="$bdetail" ;;
    bash:OK) SAFE_BASH="$bdetail" ;;
    bash:UNSAFE) UNSAFE_BASH="$bdetail" ;;
    python3:OK) SAFE_PYTHON3="$bdetail" ;;
    python3:UNSAFE) UNSAFE_PYTHON3="$bdetail" ;;
  esac
done

safe_bin_for() {
  case "$1" in
    agy) printf '%s' "$SAFE_AGY" ;;
    codex) printf '%s' "$SAFE_CODEX" ;;
    claude) printf '%s' "$SAFE_CLAUDE" ;;
    git) printf '%s' "$SAFE_GIT" ;;
    bash) printf '%s' "$SAFE_BASH" ;;
    python3) printf '%s' "$SAFE_PYTHON3" ;;
  esac
}
unsafe_reason_for() {
  case "$1" in
    agy) printf '%s' "$UNSAFE_AGY" ;;
    codex) printf '%s' "$UNSAFE_CODEX" ;;
    claude) printf '%s' "$UNSAFE_CLAUDE" ;;
    git) printf '%s' "$UNSAFE_GIT" ;;
    bash) printf '%s' "$UNSAFE_BASH" ;;
    python3) printf '%s' "$UNSAFE_PYTHON3" ;;
  esac
}

selected() {
  [[ " ${SELECTED[*]} " == *" $1 "* ]]
}

SUB_CLIS=()
for cli in "${SELECTED[@]}"; do
  if [[ "$cli" != "$HOST" ]]; then SUB_CLIS+=("$cli"); fi
done

run_cli_diagnostic() {
  local cli="$1" binary="$2"
  shift 2
  if [[ "$cli" == "$HOST" ]]; then
    "$binary" "$@"
  else
    "$BOOTSTRAP_PYTHON" -I -B - "$SCRIPT_DIR" "$cli" "$binary" "$@" <<'PY'
import os
import sys
sys.path.insert(0, os.path.realpath(sys.argv[1]))
from roundtable_rt.cli_runner import build_cli_environment

os.execve(sys.argv[3], sys.argv[3:], build_cli_environment(sys.argv[2], include_subcli_markers=False))
PY
  fi
}

echo "=== Roundtable Environment Check ==="
echo "Skill directory : ${SKILL_DIR}"
echo "State directory : ${STATE_DIR}"
echo "User config     : ${USER_CONFIG_PATH}"
echo "Host / participants: ${HOST:-unspecified} / ${SELECTED[*]}"
echo "Kernel          : $(/usr/bin/uname -srm)"
echo ""

find_broken_symlink_on_path() {
  local name="$1"
  local IFS=':'
  local dir candidate
  for dir in $PATH; do
    [[ -n "$dir" && "$dir" == /* ]] || continue
    candidate="${dir%/}/${name}"
    if [[ -L "$candidate" && ! -e "$candidate" ]]; then
      printf '%s -> %s\n' "$candidate" "$(/usr/bin/readlink "$candidate" 2>/dev/null || echo unknown)"
      return 0
    fi
  done
  return 1
}

echo "--- Required Tools ---"
for bin in "${SELECTED[@]}" git bash python3; do
  path="$(safe_bin_for "$bin")"
  unsafe="$(unsafe_reason_for "$bin")"
  if [[ -n "$path" ]]; then
    printf "  [OK]   %-10s -> %s\n" "$bin" "$path"
  elif [[ -n "$unsafe" ]]; then
    printf "  [FAIL] %-10s -> rejected unsafe binary (%s)\n" "$bin" "$unsafe"
  elif broken="$(find_broken_symlink_on_path "$bin")"; then
    printf "  [MISS] %-10s -> broken symlink (%s; target unreachable, host sandbox may hide it)\n" "$bin" "$broken"
  else
    printf "  [MISS] %-10s -> not found on PATH\n" "$bin"
  fi
done
echo ""

echo "--- Versions ---"
[[ -n "$SAFE_BASH" ]] && echo "  bash    : $("$SAFE_BASH" --version | /usr/bin/head -n 1)"
[[ -n "$SAFE_GIT" ]] && echo "  git     : $("$SAFE_GIT" --version)"
[[ -n "$SAFE_PYTHON3" ]] && echo "  python3 : $("$SAFE_PYTHON3" -I -B --version)"
for cli in "${SELECTED[@]}"; do
  cbin="$(safe_bin_for "$cli")"
  if [[ -n "$cbin" ]]; then
    printf '  %-8s: %s\n' "$cli" "$(run_cli_diagnostic "$cli" "$cbin" --version 2>/dev/null | /usr/bin/head -n 1 || echo unknown)"
  fi
done
echo ""

echo "--- CLI Capability Checks ---"
if selected agy && [[ -n "$SAFE_AGY" ]]; then
  AGY_HELP="$(run_cli_diagnostic agy "$SAFE_AGY" --help 2>&1 || true)"
  for flag in "--print" "--input-format" "--output-format" "--json-schema" "--conversation" "--mode" "--model" "--effort" "--sandbox" "--settings" "--disable-slash-commands"; do
    if [[ "$AGY_HELP" == *"$flag"* ]]; then
      echo "  [OK]   agy supports $flag"
    else
      echo "  [WARN] agy missing expected flag $flag"
    fi
  done
fi

if selected codex && [[ -n "$SAFE_CODEX" ]]; then
  if run_cli_diagnostic codex "$SAFE_CODEX" exec -s read-only -C /tmp resume --help >/dev/null 2>&1; then
    echo "  [OK]   codex exec -s read-only -C <dir> resume supported"
  else
    echo "  [WARN] codex exec resume flag ordering check failed; inspect 'codex exec --help'"
  fi
fi

if selected claude && [[ -n "$SAFE_CLAUDE" ]]; then
  CLAUDE_HELP="$(run_cli_diagnostic claude "$SAFE_CLAUDE" --help 2>/dev/null || true)"
  for flag in "--print" "--output-format" "--resume" "--json-schema" "--restricted" "--tools" "--disallowedTools" "--permission-mode" "--permission-prompts" "--strict-mcp-config" "--disable-slash-commands"; do
    if [[ "$CLAUDE_HELP" == *"$flag"* ]]; then
      echo "  [OK]   claude supports $flag"
    else
      echo "  [WARN] claude missing expected flag $flag"
    fi
  done
fi
echo ""

echo "--- Persistence & Environment Guards ---"
if selected claude; then
  "$BOOTSTRAP_PYTHON" -I -B - "$SCRIPT_DIR" "$HOST" <<'PY'
import os
import sys
sys.path.insert(0, os.path.realpath(sys.argv[1]))
from roundtable_rt.cli_runner import build_cli_environment

env = os.environ if sys.argv[2] == "claude" else build_cli_environment("claude", include_subcli_markers=False)
if env.get("CLAUDE_CODE_SKIP_PROMPT_HISTORY"):
    print("  [WARN] CLAUDE_CODE_SKIP_PROMPT_HISTORY is set; Claude session persistence may be affected")
else:
    print("  [OK]   CLAUDE_CODE_SKIP_PROMPT_HISTORY is unset")
PY
fi
"$BOOTSTRAP_PYTHON" -I -B - "$SCRIPT_DIR" "$STATE_DIR" "${SUB_CLIS[@]}" <<'PY'
import os
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, os.path.realpath(sys.argv[1]))
from roundtable_rt.config import get_configured_cli_environment


def check(label, path, *, expand_user=True):
    p = Path(path).expanduser() if expand_user else Path(path)
    parent = p
    while not parent.exists():
        parent = parent.parent
    try:
        with tempfile.TemporaryFile(dir=parent):
            pass
    except OSError as exc:
        print(f"  [WARN] {label}: {p} is not writable ({exc.strerror})")
    else:
        print(f"  [OK]   {label}: {p} (write probe in {parent})")


check("Roundtable state", sys.argv[2])
state_dirs = {
    "agy": (None, "~/.gemini/antigravity-cli"),
    "codex": ("CODEX_HOME", "~/.codex"),
    "claude": ("CLAUDE_CONFIG_DIR", "~/.claude"),
}
for cli in sys.argv[3:]:
    env_var, default = state_dirs[cli]
    configured_env = get_configured_cli_environment(cli) if env_var else {}
    if env_var and env_var in configured_env:
        configured_val = configured_env[env_var]
        if configured_val:
            if not os.path.isabs(configured_val):
                print(
                    f"  [WARN] {cli} state: configured {env_var}={configured_val!r} is not an absolute path "
                    "(Roundtable passes values literally without ~ or shell expansion; skipping write probe)"
                )
                continue
            check(f"{cli} state", configured_val, expand_user=False)
        else:
            check(f"{cli} state", default)
    else:
        inherited_val = os.environ.get(env_var) if env_var else None
        if inherited_val:
            check(f"{cli} state", inherited_val, expand_user=False)
        else:
            check(f"{cli} state", default)
PY
case "$HOST" in
  agy)
    echo "  [HINT] AGY terminal sandbox hides home paths (such as ~/.codex, ~/.claude, ~/.local/share/claude) and blocks outbound network."
    echo "  [HINT] Project-local .roundtable-tmp works inside the sandbox for Roundtable state, while invoking sub-CLIs needs host binary/state access and outbound network."
    echo "  [HINT] Use AGY's Request Review preset (or allow the required paths and API domains) when running sub-CLIs, and avoid BypassSandbox when blocked by policy hooks." ;;
  codex)
    echo "  [HINT] Codex host needs writable state and child CLI state (such as ~/.gemini/antigravity-cli, ~/.claude), plus outbound network for sub-CLIs."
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
if selected agy || selected codex; then SKILL_PATHS+=("$TARGET_BOUNDARY/.agents/skills"); fi
if selected codex; then SKILL_PATHS+=("$HOME/.agents/skills"); fi
if selected claude; then SKILL_PATHS+=("$HOME/.claude/skills" "$TARGET_BOUNDARY/.claude/skills"); fi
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
  if selected agy && [[ -n "$SAFE_AGY" ]]; then
    echo "  [INFO] agy auth: uses cached local login (use --smoke to verify headless auth)"
  fi
  if selected codex && [[ -n "$SAFE_CODEX" ]]; then
    if run_cli_diagnostic codex "$SAFE_CODEX" login status >/dev/null 2>&1; then
      echo "  [OK]   codex login status: logged in"
    else
      echo "  [WARN] codex login status: not logged in or unavailable"
    fi
  fi
  if selected claude && [[ -n "$SAFE_CLAUDE" ]]; then
    if run_cli_diagnostic claude "$SAFE_CLAUDE" auth status >/dev/null 2>&1; then
      echo "  [OK]   claude auth status: logged in"
    else
      echo "  [WARN] claude auth status: not logged in or unavailable"
    fi
  fi
fi

if [[ "$RUN_SMOKE" -eq 1 ]]; then
  echo ""
  echo "--- Live CLI Schema Smoke Check ---"
  SMOKE_ARGS=()
  for cli in "${SUB_CLIS[@]}"; do
    SMOKE_ARGS+=("$cli" "$(safe_bin_for "$cli")")
  done
  "$BOOTSTRAP_PYTHON" -I -B - "$SCRIPT_DIR" "$SAFE_GIT" ${SMOKE_ARGS[@]+"${SMOKE_ARGS[@]}"} <<'PY'
import os
import subprocess
import sys
import tempfile
sys.path.insert(0, os.path.realpath(sys.argv[1]))
from roundtable_rt.cli_runner import run_sub_cli
from roundtable_rt.git_ops import _safe_git_argv

prompt = (
    "SMOKE CHECK: Return a minimal valid RoundtableSpeechAct JSON object with "
    'type="PASS", summary="smoke ok", content="smoke ok", target=null, reply_to=null, '
    "evidence=[], block_reason=null, unblock_condition=null, requested_action=null, "
    "knowledge_updates=[], review=null, decision=null. Do not read any files."
)
failed = 0
with tempfile.TemporaryDirectory(prefix="rt-smoke-") as tmp:
    git_binary = sys.argv[2]
    if not git_binary:
        sys.exit("  [FAIL] Git did not pass the target repository's tool checks")
    subprocess.run(
        _safe_git_argv(tmp, ["init", "-q"], no_optional_locks=False, git_binary=git_binary),
        check=True,
    )
    for cli, binary in zip(sys.argv[3::2], sys.argv[4::2]):
        if not binary:
            failed += 1
            print(f"  [FAIL] {cli} did not pass the target repository's tool checks")
            continue
        res = run_sub_cli(
            participant=cli,
            repo_root=tmp,
            mode="read-only",
            prompt_text=prompt,
            timeout_seconds=60,
            verified_binary=binary,
        )
        if res.get("ok"):
            print(f"  [OK]   {cli} smoke passed (session={res.get('native_session_id')}, elapsed={res.get('elapsed_seconds')}s)")
        else:
            failed += 1
            print(f"  [FAIL] {cli} smoke failed ({res.get('error_type')}): {res.get('error_message')}")
sys.exit(1 if failed else 0)
PY
fi
