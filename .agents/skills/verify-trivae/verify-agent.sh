#!/usr/bin/env bash
# Bounded real-model smoke on isolated synthetic data.
# Uses the repo's configured query model (.env / config/models.yaml / OAuth) by default;
# pass --model <profile_id> to test another configured profile.
set -euo pipefail
cd "$(dirname "$0")/../../.."
mkdir -p data/evaluation/verify-trivae

evidence=$(mktemp -d "$PWD/data/evaluation/verify-trivae/agent.XXXXXX")
echo "Evidence: $evidence"

set +e
uv run --offline --no-sync --no-env-file python \
    .agents/skills/verify-trivae/scripts/real_agent_smoke.py "$@" \
    > "$evidence/smoke.json" 2>&1
status=$?
set -e
cat "$evidence/smoke.json"
echo "Real Agent Smoke exit: $status"
exit "$status"
