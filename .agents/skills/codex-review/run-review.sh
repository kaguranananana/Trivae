#!/usr/bin/env bash
set -euo pipefail

# Independent fresh-context Code Review via Codex CLI (read-only sandbox).
# Usage:
#   .agents/skills/codex-review/run-review.sh [--round 1|2|3] [--base <git-ref>] [--focus "<note>"] [-m <model>]

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
ROUND=1
BASE_REF=""
FOCUS=""
MODEL=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --round)
      [[ $# -ge 2 ]] || { echo "Missing value for $1" >&2; exit 2; }
      ROUND="$2"
      shift 2
      ;;
    --base)
      [[ $# -ge 2 ]] || { echo "Missing value for $1" >&2; exit 2; }
      BASE_REF="$2"
      shift 2
      ;;
    --focus)
      [[ $# -ge 2 ]] || { echo "Missing value for $1" >&2; exit 2; }
      FOCUS="$2"
      shift 2
      ;;
    -m|--model)
      [[ $# -ge 2 ]] || { echo "Missing value for $1" >&2; exit 2; }
      MODEL="$2"
      shift 2
      ;;
    -h|--help)
      sed -n '3,6p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

if ! [[ "$ROUND" =~ ^[1-9][0-9]*$ ]]; then
  echo "Invalid --round value: $ROUND (expected 1, 2, or 3)" >&2
  exit 2
fi

if [[ "$ROUND" -gt 3 ]]; then
  echo "[codex-review] Reached 3-round convergence cap (round=$ROUND). Stop auto-fixing and escalate to human to rethink the approach." >&2
  exit 3
fi

if [[ "$ROUND" -ge 2 && -z "$FOCUS" ]]; then
  echo "[codex-review] Error: --round $ROUND requires --focus with prior-round findings, fixes, and closed reasons." >&2
  exit 2
fi

# Locate codex binary even in minimal non-login shells.
CODEX_BIN="$(command -v codex || true)"
if [[ -z "$CODEX_BIN" ]]; then
  for candidate in /opt/homebrew/bin/codex /usr/local/bin/codex; do
    if [[ -x "$candidate" ]]; then
      CODEX_BIN="$candidate"
      break
    fi
  done
fi

if [[ -z "$CODEX_BIN" ]]; then
  echo "[codex-review] Error: codex CLI not found in PATH or /opt/homebrew/bin/codex." >&2
  exit 127
fi

if ! "$CODEX_BIN" login status >/dev/null 2>&1; then
  echo "[codex-review] Error: Codex CLI is not logged in. Run 'codex login' in your terminal first." >&2
  exit 1
fi

cd "$REPO_ROOT"

if [[ -n "$BASE_REF" ]]; then
  if ! git rev-parse --verify "${BASE_REF}^{commit}" >/dev/null 2>&1; then
    echo "[codex-review] Error: invalid --base ref '$BASE_REF'." >&2
    exit 2
  fi
  DIFF_RC=0
  git diff --quiet "$BASE_REF" -- || DIFF_RC=$?
  if [[ "$DIFF_RC" -gt 1 ]]; then
    echo "[codex-review] Error: git diff failed (exit $DIFF_RC)." >&2
    exit "$DIFF_RC"
  fi
  UNTRACKED="$(git ls-files --others --exclude-standard)"
  if [[ "$DIFF_RC" -eq 0 && -z "$UNTRACKED" ]]; then
    echo "No diff against $BASE_REF to review."
    exit 0
  fi
  SCOPE_INSTRUCTION="审查当前工作区相对 ${BASE_REF} 的改动（运行 git status --short --untracked-files=all、git diff ${BASE_REF} --，以及必要时查看新增未跟踪文件）。"
else
  STATUS_OUT="$(git status --porcelain --untracked-files=all)"
  if [[ -z "$STATUS_OUT" ]]; then
    echo "No uncommitted changes to review."
    exit 0
  fi
  SCOPE_INSTRUCTION="审查当前所有未提交改动（运行 git status --short --untracked-files=all、git diff、git diff --cached，以及必要时查看新增未跟踪文件）。"
fi

ROUND_INSTRUCTION="当前为第 ${ROUND}/3 轮审查。"
if [[ "$ROUND" -ge 2 ]]; then
  ROUND_INSTRUCTION="${ROUND_INSTRUCTION}请结合下方「额外关注点」中的上一轮意见、本轮修复说明与已关闭理由，聚焦增量修复与回归风险，不重复已解决或已说明关闭的意见；若存在同类问题，请一次性按问题类型指出。"
fi

FOCUS_BLOCK=""
if [[ -n "$FOCUS" ]]; then
  FOCUS_BLOCK=$'\n额外关注点：'"${FOCUS}"
fi

PROMPT=$(cat <<EOF
你是本仓库的独立上下文 Code Reviewer，只读审查，严禁修改任何文件。
请严格按以下步骤执行：
1. 先阅读根目录的 AGENTS.md 和 REVIEW.md。
2. ${SCOPE_INSTRUCTION}
3. 对照 REVIEW.md 的故障模式、风险分级、跳过路径与收敛规则进行审查。
4. 严格按 REVIEW.md 第 4 节格式输出：
   - 首行直接给出计数总结（如 "Found 1 Important, 1 Nit, 0 Pre-existing." 或 "No issues found."）。
   - 每条意见必须附带真实 file:line 证据与触发路径，按 [Important] / [Nit]（最多 2 条） / [Pre-existing] 分级。
   - 忽略已被 ruff / mypy 覆盖的格式与类型问题。
   - 若命中 Medium / High 风险路径，顺带核对验证证据与回滚说明是否充分。
${ROUND_INSTRUCTION}${FOCUS_BLOCK}
EOF
)

TMP_OUT="$(mktemp -t codex-review.XXXXXX)"
trap 'rm -f "$TMP_OUT"' EXIT

CMD=("$CODEX_BIN" exec --sandbox read-only --ephemeral -C "$REPO_ROOT" -o "$TMP_OUT")
if [[ -n "$MODEL" ]]; then
  CMD+=(-m "$MODEL")
fi
CMD+=("$PROMPT")

"${CMD[@]}" >/dev/null
cat "$TMP_OUT"
