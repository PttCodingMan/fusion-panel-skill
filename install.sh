#!/bin/bash
set -e

SKILL_SRC="$(cd "$(dirname "$0")/fusion-panel" && pwd)"
SKILL_DST="$HOME/.claude/skills/fusion-panel"

echo "Installing fusion-panel skill..."
rm -rf "$SKILL_DST"
cp -r "$SKILL_SRC" "$SKILL_DST"

echo "Installed: $SKILL_DST"
echo "Files:"
find "$SKILL_DST" -type f | sed "s|$SKILL_DST/|  |"
