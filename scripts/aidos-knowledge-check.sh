#!/usr/bin/env bash
# aidos-knowledge-check.sh — used in product repos' CI on pull requests.
# Fails when a PR changes "contract" paths (public headers, schema, parameter enums, API route tables,
# addon export schema) without touching any knowledge/docs file, unless the PR body says "knowledge: not needed".
# Usage: aidos-knowledge-check.sh BASE_SHA HEAD_SHA [PR_BODY_FILE]
set -euo pipefail
base="${1:?base sha}"; head="${2:?head sha}"; body="${3:-}"
if [ -n "$body" ] && [ -f "$body" ] && grep -qiE 'knowledge:[[:space:]]*not needed' "$body"; then
  echo "knowledge check: waived in PR body"; exit 0
fi
changed="$(git diff --name-only "$base" "$head")"
contract_re='(^|/)(config\.h|PluginParameters\.h|.*PluginIds\.h|.*PluginIds\.hpp|schema\.sql|repository\.py|api/routes?\.py|GoldIntel\.toc|Core\.lua|manifest\.py|wrangler\.toml|prisma/schema\.prisma|drizzle\.config\.ts)$'
docs_re='(^|/)(knowledge/|docs/|README\.md|CHANGELOG\.md)'
contract="$(printf '%s\n' "$changed" | grep -E "$contract_re" || true)"
docs="$(printf '%s\n' "$changed" | grep -E "$docs_re" || true)"
if [ -n "$contract" ] && [ -z "$docs" ]; then
  echo "knowledge check FAILED: contract files changed without docs/knowledge updates:"
  printf '%s\n' "$contract" | sed 's/^/  /'
  echo "Update docs/knowledge, or write 'knowledge: not needed (<reason>)' in the PR body."
  exit 1
fi
echo "knowledge check: ok"
