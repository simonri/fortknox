#!/usr/bin/env bash
# Lists the worktrees under .claude/worktrees and whether each can go: its work is safe elsewhere, it has no
# uncommitted changes, no process (a Claude session, a dev server) is working in it, and no live agent holds its lock
# (an agent has no process there between two commands). Work is safe when
#   - a worktree on a branch: the branch is merged into origin/master;
#   - a detached worktree (the port's agents work detached): its HEAD is in origin/master or in a branch on origin.
#
#   scripts/worktree-prune.sh            report only
#   scripts/worktree-prune.sh --remove   also remove the ones that can go, with their local branches
set -euo pipefail

MAIN="$(cd "$(git rev-parse --git-common-dir)/.." && pwd)"
REMOVE=false
[ "${1:-}" = "--remove" ] && REMOVE=true

git -C "$MAIN" fetch --quiet --prune origin

in_use() {
  local dir="$1" link
  for link in /proc/[0-9]*/cwd; do
    case "$(readlink "$link" 2>/dev/null)/" in "$dir"/*) return 0 ;; esac
  done
  return 1
}

# Whether git's lock on the worktree names a process that is still running ("claude agent <id> (pid 123 start 456)").
locked_by_agent() {
  local reason pid
  reason="$(cat "$(git -C "$1" rev-parse --absolute-git-dir 2>/dev/null)/locked" 2>/dev/null || true)"
  pid="$(sed -nE 's/.*\(pid ([0-9]+).*/\1/p' <<< "$reason")"
  [ -n "$pid" ] && [ -d "/proc/$pid" ]
}

# Whether a commit is in origin/master or in any branch on origin (other remotes don't count).
on_origin() {
  local commit="$1" refs
  git -C "$MAIN" merge-base --is-ancestor "$commit" origin/master 2>/dev/null && return 0
  refs="$(git -C "$MAIN" for-each-ref --contains "$commit" --format='%(refname)' refs/remotes/origin/ 2>/dev/null || true)"
  [ -n "$(printf '%s\n' "$refs" | grep -v -e '^refs/remotes/origin/HEAD$' -e '^$' || true)" ]
}

git -C "$MAIN" worktree list --porcelain | awk '/^worktree /{print substr($0, 10)}' | while IFS= read -r dir; do
  case "$dir" in "$MAIN"/.claude/worktrees/*) ;; *) continue ;; esac
  name="${dir##*/}"
  branch="$(git -C "$dir" branch --show-current 2>/dev/null || true)"
  head="$(git -C "$dir" rev-parse --verify --quiet HEAD 2>/dev/null || true)"
  reasons=()
  if [ -n "$branch" ]; then
    git -C "$MAIN" merge-base --is-ancestor "$branch" origin/master 2>/dev/null || reasons+=("not merged")
  elif [ -z "$head" ] || ! on_origin "$head"; then
    reasons+=("not pushed")
  fi
  [ -n "$(git -C "$dir" status --porcelain 2>/dev/null)" ] && reasons+=("uncommitted changes")
  in_use "$dir" && reasons+=("in use")
  locked_by_agent "$dir" && reasons+=("an agent's")

  label="${branch:-detached ${head:0:8}}"
  if [ "${#reasons[@]}" -gt 0 ]; then
    printf 'keep    %-32s %-36s %s\n' "$name" "$label" "$(IFS=,; echo "${reasons[*]}")"
  elif $REMOVE; then
    git -C "$MAIN" worktree unlock "$dir" 2>/dev/null || true
    git -C "$MAIN" worktree remove "$dir"
    if [ -n "$branch" ]; then
      git -C "$MAIN" branch -d "$branch" > /dev/null
    fi
    printf 'removed %-32s %s\n' "$name" "$label"
  else
    printf 'can go  %-32s %s\n' "$name" "$label"
  fi
done
git -C "$MAIN" worktree prune
