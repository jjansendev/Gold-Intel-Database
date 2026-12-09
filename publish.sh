#!/usr/bin/env bash
# Publish a directory as the single commit of the `data` branch (history is not kept: every publish
# is one fresh root commit, force-pushed, so the branch stays the size of one snapshot set).
#
#   publish.sh <data-dir>
#
# Environment:
#   REMOTE_URL     where to push (may carry a token; it is never echoed, and git's own messages are
#                  filtered through a redactor before they reach the log)
#   BRANCH         branch to replace (default: data)
#   EXPECT_FILE    file holding the commit this job last saw on the branch ("" = branch did not exist).
#                  The push only goes through while the branch is still at that commit, so two jobs can
#                  never interleave their files: the loser adopts what is published and pushes nothing.
#   MAX_BRANCH_MB  warn above this size (default 900; GitHub asks repositories to stay under 1 GB)
#
# Exit: 0 published, 3 someone else published first (their data is now in <data-dir>), 1 failed.
set -euo pipefail
set +x

dir=${1:?usage: publish.sh <data-dir>}
: "${REMOTE_URL:?REMOTE_URL is required}"
branch=${BRANCH:-data}
expect_file=${EXPECT_FILE:-}
max_mb=${MAX_BRANCH_MB:-900}

redact() { sed -E 's#(https?://)[^/@[:space:]]*@#\1***@#g'; }
remote_head() { git ls-remote "$REMOTE_URL" "refs/heads/$branch" 2> >(redact >&2) | cut -f1; }

adopt() {   # replace <data-dir> with what is published now
  local tmp
  tmp=$(mktemp -d)
  git clone -q --depth 1 --branch "$branch" "$REMOTE_URL" "$tmp/data" 2> >(redact >&2)
  rm -rf "$tmp/data/.git"
  find "$dir" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
  cp -a "$tmp/data/." "$dir/"
  rm -rf "$tmp"
}

# Never publish a directory without a readable format-1 manifest (a killed or failed round).
python3 - "$dir/manifest.json" 2>/dev/null <<'PY' || { echo "::error::publish: no valid manifest.json, nothing published"; exit 1; }
import json, sys
m = json.load(open(sys.argv[1]))
assert isinstance(m, dict) and m.get("format") == 1 and isinstance(m.get("snapshots"), list)
PY

head_now=$(remote_head)
if [ -n "$expect_file" ] && [ -f "$expect_file" ]; then
  expected=$(cat "$expect_file")
  if [ "$expected" != "$head_now" ]; then
    echo "::warning::publish: the $branch branch moved since this job last saw it; adopting it, nothing pushed this round"
    adopt
    printf '%s' "$head_now" > "$expect_file"
    exit 3
  fi
fi

rm -rf "$dir/.git"
find "$dir" -name '*.tmp' -type f -delete
git -C "$dir" init -q -b "$branch"
git -C "$dir" config user.name "github-actions[bot]"
git -C "$dir" config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git -C "$dir" add -A
git -C "$dir" commit -q -m "Snapshot $(date -u +%Y-%m-%dT%H:%MZ)"
new=$(git -C "$dir" rev-parse HEAD)
# --force-with-lease with an explicit value: refused if the branch is no longer at $head_now
if ! git -C "$dir" push -q --force-with-lease="refs/heads/$branch:$head_now" "$REMOTE_URL" "HEAD:refs/heads/$branch" 2> >(redact >&2); then
  rm -rf "$dir/.git"
  after=$(remote_head || true)
  if [ -n "$after" ] && [ "$after" != "$head_now" ]; then
    echo "::warning::publish: someone else published during this push; adopting it"
    adopt
    [ -n "$expect_file" ] && printf '%s' "$after" > "$expect_file"
    exit 3
  fi
  echo "::warning::publish: push failed; the files stay for the next round"
  exit 1
fi
rm -rf "$dir/.git"
[ -n "$expect_file" ] && printf '%s' "$new" > "$expect_file"

mb=$(du -sm "$dir" | cut -f1)
echo "data branch size: ${mb} MB (one commit)"
if [ "$mb" -gt "$max_mb" ]; then
  echo "::warning::data branch is ${mb} MB (over ${max_mb} MB): lower KEEP_HOURS or HISTORY_DAYS"
fi
