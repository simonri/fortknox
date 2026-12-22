#!/usr/bin/env bash
# Lands this branch on master, one branch at a time: merges origin/master in, runs the full checks, pushes, waits
# for the pull request's CI, merges it and waits for the deploy (when deploy.yml runs on pushes to master; it is
# dispatch-only until switch-on). Run it only when asked to merge.
#
# When GitHub refuses to start the CI jobs over billing, and only then, scripts/ci_rest.sh runs the rest of CI here
# instead and the pull request gets a comment saying so. A job that ran and failed always stops the landing.
#
#   scripts/land.sh    opens the pull request if there is none (title and body from the commits)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
GH="$(command -v /usr/bin/gh || command -v gh)"

BRANCH="$(git branch --show-current)"
case "$BRANCH" in
  "" | master | main) echo "Land from a feature branch, not '${BRANCH:-a detached HEAD}'." >&2; exit 1 ;;
esac
if [ -n "$(git status --porcelain)" ]; then
  echo "Commit or discard your changes first:" >&2
  git status --short >&2
  exit 1
fi

step() { printf '\n== %s\n' "$*"; }

# Whether deploy.yml runs on pushes (to master): a `push` key in its `on:` block, or `on: push` / `on: [push, ...]`.
deploys_on_push() {
  awk '
    /^on:/ { if ($0 ~ /push/) found = 1; on = 1; next }
    on && /^[^ #]/ { on = 0 }
    on && /^  push:/ { found = 1 }
    END { exit !found }
  ' "$ROOT/.github/workflows/deploy.yml"
}

catch_up() {
  git fetch --quiet origin master
  if git merge-base --is-ancestor origin/master HEAD; then
    return 1
  fi
  step "Merging origin/master into $BRANCH"
  if ! git merge --no-edit origin/master; then
    echo "Merge conflicts. Resolve them (regenerate clients with 'make clients' rather than merging them by hand;" >&2
    echo "point a new migration's down_revision at master's head), commit, and run scripts/land.sh again." >&2
    exit 1
  fi
  return 0
}

# Whether every failed check of a commit is a job GitHub never started because of billing.
ci_blocked_by_billing() {
  local ids id
  ids="$("$GH" api "repos/{owner}/{repo}/commits/$1/check-runs?per_page=100" \
    --jq '.check_runs[] | select(.conclusion != null and (.conclusion | IN("success", "skipped", "neutral") | not)) | .id')" || return 1
  [ -n "$ids" ] || return 1
  for id in $ids; do
    "$GH" api "repos/{owner}/{repo}/check-runs/$id/annotations" --jq '.[].message' \
      | grep -q "^The job was not started because recent account payments have failed" || return 1
  done
}

catch_up || true
step "Full checks"
scripts/check.sh --full

step "Pushing $BRANCH"
git push --quiet -u origin HEAD

open_pr() {
  "$GH" pr list --head "$BRANCH" --state open --json number --jq '.[0].number // empty'
}
PR="$(open_pr)"
if [ -z "$PR" ]; then
  step "Opening a pull request"
  "$GH" pr create --base master --head "$BRANCH" --fill
  PR="$(open_pr)"
fi

while true; do
  step "Waiting for CI on #$PR"
  sleep 10
  if ! "$GH" pr checks "$PR" --watch --fail-fast; then
    HEAD_SHA="$(git rev-parse HEAD)"
    if ! ci_blocked_by_billing "$HEAD_SHA"; then
      echo "CI failed on #$PR." >&2
      exit 1
    fi
    step "GitHub did not start CI (billing): running the rest of it here"
    scripts/ci_rest.sh
    "$GH" pr comment "$PR" --body "GitHub Actions did not start CI for ${HEAD_SHA:0:9} (account billing). Its checks ran locally instead and passed: scripts/check.sh --full and scripts/ci_rest.sh."
  fi
  # Master moved while CI ran: test the combination, not each half.
  if catch_up; then
    scripts/check.sh --full
    git push --quiet origin HEAD
    continue
  fi
  break
done

step "Merging #$PR"
"$GH" pr merge "$PR" --merge
SHA="$("$GH" pr view "$PR" --json mergeCommit --jq .mergeCommit.oid)"

if ! deploys_on_push; then
  echo "Landed #$PR as ${SHA:0:7}. deploy.yml has no push trigger, so nothing deploys it."
  exit 0
fi

step "Waiting for the deploy of ${SHA:0:7}"
RUN=""
for _ in $(seq 30); do
  RUN="$("$GH" run list --workflow deploy.yml --commit "$SHA" --json databaseId --jq '.[0].databaseId // empty')"
  [ -n "$RUN" ] && break
  sleep 10
done
if [ -z "$RUN" ]; then
  echo "No deploy started for ${SHA:0:7} (nothing it deploys changed)."
  exit 0
fi
if ! "$GH" run watch "$RUN" --exit-status > /dev/null; then
  echo "Deploy $RUN failed: $("$GH" run view "$RUN" --json url --jq .url)" >&2
  echo "Rerun it ('gh run rerun $RUN --failed') rather than fixing forward: a later push only deploys what it changed." >&2
  exit 1
fi
echo "Landed #$PR as ${SHA:0:7} and deployed."
