#!/bin/bash
# Publish the P2P2027 trip documents (github.com/mindaika/expert-spoon) so edits
# made on GitHub appear on the site. Run from cron every 2 minutes.
#
# How: fetch origin/main into the local expert-spoon clone (objects and refs
# only; the working tree is never touched, so local work can't be
# overwritten), validate each published document in that commit, then write
# copies into PUBLISH_DIR. trip-api mounts only PUBLISH_DIR, so nothing else in
# the repo (other files, symlinks, .git) is reachable from the container.
#
# A document is published only if, in origin/main, it is a regular
# non-executable file (git mode 100644; a symlink is 120000), at most
# MAX_BYTES, and valid UTF-8. Any failure leaves the previously published
# copies in place.
#
# Logs to $STATE_DIR/sync.log only when something is published or fails.

set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"
# Overridable for testing.
REPO="${TRIP_DOCS_REPO:-$SOURCE_DIR/expert-spoon}"
PUBLISH_DIR="${TRIP_DOCS_PUBLISH_DIR:-$HOME/.local/share/p2p2027-docs}"
STATE_DIR="${TRIP_DOCS_STATE_DIR:-$HOME/.local/state/sync-trip-docs}"
# Read-only deploy key for expert-spoon (GitHub repo Settings -> Deploy keys).
# It can't push, or reach any other repo, so this unattended job never holds
# the personal key.
SSH_KEY="${TRIP_DOCS_SSH_KEY:-$HOME/.ssh/expert-spoon-deploy}"

DOCS=(trip-tracker.md budget.md)
MAX_BYTES=$((1024 * 1024))

mkdir -p "$STATE_DIR" "$PUBLISH_DIR"
exec >>"$STATE_DIR/sync.log" 2>&1
ts() { date '+%Y-%m-%d %H:%M:%S'; }

# One run at a time, in a directory only this user can write.
exec 9>"$STATE_DIR/sync.lock"
flock -n 9 || exit 0

# Never wait on a prompt or a dead connection: a hung fetch would hold the
# lock and silently stop every later run.
# Only the deploy key: IdentitiesOnly and no agent, so ssh can't fall back to
# the personal key. Host key must already be in known_hosts.
if [ ! -r "$SSH_KEY" ]; then
    echo "$(ts) failed: deploy key $SSH_KEY is missing or unreadable"
    exit 1
fi
export GIT_TERMINAL_PROMPT=0
export GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=yes"
if ! timeout --kill-after=10s 60s git -C "$REPO" fetch -q origin main; then
    echo "$(ts) failed: fetch from origin timed out or errored"
    exit 1
fi
commit="$(git -C "$REPO" rev-parse --verify -q origin/main^{commit})"

# Nothing new since the last publish, or a commit already rejected (logged
# once, not every run).
last_file="$STATE_DIR/published-commit"
rejected_file="$STATE_DIR/rejected-commit"
for f in "$last_file" "$rejected_file"; do
    if [ -f "$f" ] && [ "$(cat "$f")" = "$commit" ]; then
        exit 0
    fi
done
reject() {
    echo "$(ts) rejected ${commit:0:7}: $1"
    echo "$commit" >"$rejected_file"
    exit 1
}

# Validate every document before publishing any, so the two stay in step.
staged=()
cleanup() { rm -f "${staged[@]}"; }
trap cleanup EXIT
for doc in "${DOCS[@]}"; do
    entry="$(git -C "$REPO" ls-tree "$commit" -- "$doc")"
    read -r mode type _ _ <<<"$entry" || true
    if [ "${mode:-}" != "100644" ] || [ "${type:-}" != "blob" ]; then
        reject "$doc is missing or not a regular file (mode '${mode:-none}')"
    fi
    size="$(git -C "$REPO" cat-file -s "$commit:$doc")"
    if [ "$size" -gt "$MAX_BYTES" ]; then
        reject "$doc is $size bytes (limit $MAX_BYTES)"
    fi
    tmp="$(mktemp "$PUBLISH_DIR/.$doc.XXXXXX")"
    staged+=("$tmp")
    git -C "$REPO" cat-file blob "$commit:$doc" >"$tmp"
    if ! iconv -f UTF-8 -t UTF-8 "$tmp" >/dev/null 2>&1; then
        reject "$doc is not valid UTF-8"
    fi
done

# Swap in each copy with an atomic rename; mktemp files are already mode 600.
for i in "${!DOCS[@]}"; do
    mv -f "${staged[$i]}" "$PUBLISH_DIR/${DOCS[$i]}"
done
staged=()
echo "$commit" >"$last_file"
# Commit hash only: commit messages are repo-controlled text.
echo "$(ts) published ${commit:0:7}"
