#!/usr/bin/env bash
# Independent, explicit browser E2E; never invoked by regular pytest or verify.sh.
set -euo pipefail
cd "$(dirname "$0")/../../.."

usage() {
    cat <<'EOF'
Usage: verify-web.sh [--only <scope[,scope...]>] [--negative-control]

Scopes:
  all             Run all pages (default)
  chat            Main chat page (/)
  admin           All covered admin tabs (admin-overview,admin-models,admin-groups,admin-traces)
  admin-overview  Admin overview tab (/admin)
  admin-models    Admin models tab (/admin?tab=models)
  admin-groups    Admin groups tab (/admin?tab=groups)
  admin-traces    Admin traces tab (/admin?tab=traces)
EOF
}

only_scopes=""
negative_control=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --only)
            [[ $# -ge 2 && -n "$2" ]] || { echo "Missing value for --only" >&2; usage >&2; exit 2; }
            only_scopes="${only_scopes:+$only_scopes,}$2"
            shift 2
            ;;
        --only=*)
            value="${1#--only=}"
            [[ -n "$value" ]] || { echo "Missing value for --only" >&2; usage >&2; exit 2; }
            only_scopes="${only_scopes:+$only_scopes,}$value"
            shift
            ;;
        --negative-control)
            negative_control=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

command -v node >/dev/null || { echo "node not installed" >&2; exit 2; }
resolve_args=(--resolve-scopes)
if [[ -n "$only_scopes" ]]; then
    resolve_args+=(--only "$only_scopes")
fi
if [[ "$negative_control" == 1 ]]; then
    resolve_args+=(--negative-control)
fi
resolved_scopes=$(node .agents/skills/verify-trivae/scripts/browser_e2e.mjs "${resolve_args[@]}")

chrome="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
[[ -x "$chrome" ]] || { echo "Chrome not found: $chrome" >&2; exit 2; }
[[ -d web/node_modules/playwright-core ]] || { echo "Run pnpm -C web install --frozen-lockfile first" >&2; exit 2; }
command -v pnpm >/dev/null || { echo "pnpm not installed" >&2; exit 2; }

mkdir -p data/evaluation/verify-trivae
evidence=$(mktemp -d "$PWD/data/evaluation/verify-trivae/browser.XXXXXX")
scratch=$(mktemp -d "${TMPDIR:-/tmp}/trivae-browser.XXXXXX")
server_pid=""
cleanup() {
    if [[ -n "$server_pid" ]]; then
        kill "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
    fi
    rm -rf -- "$scratch"
    echo "Removed scratch: $scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
echo "Evidence: $evidence"
echo "Scopes: $resolved_scopes"

# Build BEFORE FastAPI starts: create_web_app discovers the static directory at startup.
# This also works on a fresh clone without an existing web/dist.
if ! pnpm -C web build > "$evidence/build.log" 2>&1; then
    echo "Frontend build failed; see $evidence/build.log" >&2; exit 1
fi
port=$(.venv/bin/python -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
fixture_args=()
if [[ "$negative_control" == 1 ]]; then
    fixture_args+=(--invalid-citation)
fi
# Never read the project dotenv file, real chat data, host mail config, or host OneBot/QR config. No external LLM requests.
env -u OPENAI_API_KEY -u DEEPSEEK_API_KEY -u OPENROUTER_API_KEY \
    -u TRIVAE_ONEBOT_HEALTH_URL -u TRIVAE_ONEBOT_QR_PATH -u TRIVAE_ONEBOT_QR_DOCKER_CONTAINER \
    -u TRIVAE_ADMIN_PASSWORD \
    -u TRIVAE_SMTP_HOST -u TRIVAE_SMTP_PORT -u TRIVAE_SMTP_USERNAME -u TRIVAE_SMTP_PASSWORD \
    -u TRIVAE_MAIL_FROM -u TRIVAE_MAIL_TO \
    TRIVAE_ADMIN_DISABLE_MAIL_ENV_FILES=1 \
    uv run --offline --no-sync --no-env-file python \
    .agents/skills/verify-trivae/scripts/fixture_server.py --scratch "$scratch" --port "$port" ${fixture_args[@]+"${fixture_args[@]}"} \
    > "$evidence/server.log" 2>&1 &
server_pid=$!

ready=0
for ((i=0; i<100; i++)); do
    if curl --noproxy '*' --silent --fail --max-time 1 "http://127.0.0.1:$port/api/readiness" > "$evidence/readiness.json"; then
        ready=1
        break
    fi
    if ! kill -0 "$server_pid" 2>/dev/null; then break; fi
    sleep 0.2
done
if [[ "$ready" != 1 ]]; then
    echo "Fixture server not ready; see $evidence/server.log" >&2
    exit 1
fi

set +e
node .agents/skills/verify-trivae/scripts/browser_e2e.mjs "http://127.0.0.1:$port" "$evidence" "$chrome" --only "$resolved_scopes" \
    > "$evidence/browser.log" 2>&1
status=$?
set -e
cat "$evidence/browser.log"
echo "Browser E2E exit: $status"
exit "$status"
