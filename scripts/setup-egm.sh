#!/usr/bin/env bash
# Install Google's Elephant-Goldfish Model (EGM) for Cursor local Agent.
# Spec-driven development plugin: https://github.com/google/elephant-goldfish-model
set -euo pipefail

EGM_REPO_URL="${EGM_REPO_URL:-https://github.com/google/elephant-goldfish-model.git}"
EGM_REF="${EGM_REF:-main}"
EGM_CANDIDATE="${EGM_CANDIDATE:-$HOME/.cursor/plugins/local/egm}"
WORKDIR="${TMPDIR:-/tmp}/egm-setup-$$"

cleanup() {
  rm -rf "$WORKDIR"
}
trap cleanup EXIT

echo "Installing EGM (Elephant-Goldfish Model) for Cursor..."
echo "  Source: $EGM_REPO_URL @$EGM_REF"
echo "  Target: $EGM_CANDIDATE"

git clone --depth 1 --branch "$EGM_REF" "$EGM_REPO_URL" "$WORKDIR"
cd "$WORKDIR"
SOURCE_SHA="$(git rev-parse HEAD)"

if [[ -d "$EGM_CANDIDATE" ]]; then
  echo "Removing previous install at $EGM_CANDIDATE"
  rm -rf "$EGM_CANDIDATE"
fi

mkdir -p "$(dirname "$EGM_CANDIDATE")"
mkdir "$EGM_CANDIDATE"
cp -R .cursor-plugin skills agents resources docs LICENSE "$EGM_CANDIDATE/"
cp plugin.json "$EGM_CANDIDATE/" 2>/dev/null || true
printf '%s\n' "$SOURCE_SHA" > "$EGM_CANDIDATE/.egm-source-sha"

SKILL_COUNT="$(find "$EGM_CANDIDATE/skills" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ')"
AGENT_COUNT="$(find "$EGM_CANDIDATE/.cursor-plugin/agents" -name '*.md' | wc -l | tr -d ' ')"

echo
echo "EGM installed."
echo "  Commit:  $SOURCE_SHA"
echo "  Skills:  $SKILL_COUNT"
echo "  Reviewers: $AGENT_COUNT"
echo "  EGM_ROOT: $EGM_CANDIDATE"
echo
echo "Next steps:"
echo "  1. Reload Cursor (or restart the agent) so the local plugin loads."
echo "  2. Confirm EGM skills appear (egm-brainstorm, egm-draft, egm-review, ...)."
echo "  3. In chat, set context with:"
echo "       EGM_ROOT: $EGM_CANDIDATE"
echo "  4. For an existing codebase map: /egm-bootstrap src"
echo "  5. For a new feature: /egm-brainstorm <idea>"
echo
echo "Approved designs belong in docs/designs/. Scratch drafts go to .dev/docs/."
