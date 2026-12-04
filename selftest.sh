#!/usr/bin/env bash
# Offline self-test: no network, no API key, no project changes.
#
#   ./selftest.sh            compile + unit tests + deterministic smoke trace
#   ./selftest.sh --online   also summarize two turns with the cheap model
set -euo pipefail

PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${PYTHON:-python3}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "1/3 compile"
"$PYTHON" -m compileall -q "$PKG_DIR/skill/scripts" "$PKG_DIR/tests"

echo "2/3 unit tests"
"$PYTHON" -m unittest discover -s "$PKG_DIR/tests" -t "$PKG_DIR"

echo "3/3 deterministic smoke trace"
"$PYTHON" "$PKG_DIR/skill/scripts/session_debug.py" prepare \
  "$PKG_DIR/examples/synthetic_abc_session.json" \
  --out-dir "$TMP" --name smoke --no-summaries >/dev/null
grep -q "Session trace" "$TMP/smoke.trace.md"
grep -q "msg_syn_0018" "$TMP/smoke.trace.jsonl"
grep -q "Repeated tool calls" "$TMP/smoke.trace.md"
echo "offline self-test passed"

if [[ "${1:-}" == "--online" ]]; then
  if [[ -z "${DEEPSEEK_API_KEY:-}" ]]; then
    echo "error: --online needs DEEPSEEK_API_KEY" >&2
    exit 2
  fi
  echo "4/4 online check (two turns, cheap model)"
  "$PYTHON" "$PKG_DIR/skill/scripts/session_debug.py" summarize \
    "$TMP/smoke.facts.json" \
    --out "$TMP/smoke.summaries.json" \
    --skill-name abc-score-writer --limit 2 --jobs 2 >/dev/null
  echo "online check passed"
fi
