#!/usr/bin/env bash
# Install the session-debugger skill for OpenCode.
#
#   ./install.sh                 # current project: ./.opencode/skills/
#   ./install.sh --project DIR   # another project
#   ./install.sh --global        # every project: ~/.config/opencode/skills/
#
# OpenCode auto-discovers skills under .opencode/skills, so no opencode.json is
# required. Pass --with-config to also write a minimal one if the project has
# none.
set -euo pipefail

PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERSION="$(tr -d '[:space:]' < "$PKG_DIR/VERSION")"

MODE="project"
TARGET="$PWD"
FORCE=0
WITH_CONFIG=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

  (no options)          Install into ./.opencode/skills/session-debugger
  --project DIR         Install into DIR/.opencode/skills/session-debugger
  --global              Install into ${XDG_CONFIG_HOME:-~/.config}/opencode/skills
  --with-config         Also write DIR/opencode.json if none exists
  --force               Replace an existing installation
  -h, --help            Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)     MODE="project"; TARGET="${2:?--project needs a directory}"; shift 2 ;;
    --global)      MODE="global"; shift ;;
    --with-config) WITH_CONFIG=1; shift ;;
    --force)       FORCE=1; shift ;;
    -h|--help)     usage; exit 0 ;;
    *)             echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ "$MODE" == "global" ]]; then
  SKILLS_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/opencode/skills"
else
  mkdir -p "$TARGET"
  SKILLS_DIR="$TARGET/.opencode/skills"
fi

DEST="$SKILLS_DIR/session-debugger"

if [[ -e "$DEST" && "$FORCE" != 1 ]]; then
  echo "session-debugger is already installed at $DEST" >&2
  echo "re-run with --force to replace it" >&2
  exit 1
fi

mkdir -p "$SKILLS_DIR"
rm -rf "$DEST"
cp -R "$PKG_DIR/skill" "$DEST"
# A package that was used in place may have bytecode caches; never install them.
find "$DEST" -name __pycache__ -type d -prune -exec rm -rf {} +
find "$DEST" -name '*.pyc' -delete
printf '%s\n' "$VERSION" > "$DEST/.package-version"

if [[ "$MODE" == "project" && "$WITH_CONFIG" == 1 ]]; then
  CONFIG="$TARGET/opencode.json"
  if [[ -e "$CONFIG" ]]; then
    echo "left existing config untouched: $CONFIG"
  else
    cp "$PKG_DIR/opencode.json.example" "$CONFIG"
    echo "wrote minimal config: $CONFIG"
  fi
fi

echo "installed session-debugger $VERSION"
echo "  skill: $DEST"
if [[ "$MODE" == "global" ]]; then
  echo "  scope: global (available in every OpenCode project)"
else
  echo "  scope: project ($TARGET)"
fi
echo
echo "Next:"
echo "  ./bin/debug-session <session.json> --skill <skill-dir>            # deterministic trace + summaries"
echo "  ./bin/debug-session <session.json> --skill <skill-dir> --analyze  # full report"
echo "  ./selftest.sh                                                     # offline smoke test"
echo
echo "For the LLM steps, put DEEPSEEK_API_KEY in $PKG_DIR/.env or your environment."
if [[ "$MODE" == "global" ]]; then
  echo
  echo "In any project, open OpenCode and ask it to use the session-debugger skill."
else
  echo
  echo "In this project, open OpenCode and ask it to use the session-debugger skill."
fi
