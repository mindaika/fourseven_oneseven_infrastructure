#!/bin/bash
# Publish the P2P2027 trip documents (github.com/mindaika/expert-spoon) so edits
# made on GitHub appear on the site, and build the map's driving routes
# (trip_route.py, route.json). Run from cron every 2 minutes.
#
# How: fetch origin/main into the local expert-spoon clone (objects and refs
# only; the working tree is never touched, so local work can't be
# overwritten), validate each published document in that commit, then write
# copies into PUBLISH_DIR. trip-api mounts only PUBLISH_DIR, so nothing else in
# the repo (other files, symlinks, .git) is reachable from the container.
#
# A document is published only if, in origin/main, it is a regular
# non-executable file (git mode 100644; a symlink is 120000), at most
# MAX_BYTES, and valid UTF-8; waypoints.json (optional) must also pass
# `trip_route.py validate`. Any failure leaves the previously published
# copies in place.
#
# Logs to $STATE_DIR/sync.log only when something is published or fails.

set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Deployed by install-trip-sync.sh into ~/.local/lib/trip-sync/current, so
# paths don't depend on where this file lives. Overridable for testing.
REPO="${TRIP_DOCS_REPO:-$HOME/Source/expert-spoon}"
PUBLISH_DIR="${TRIP_DOCS_PUBLISH_DIR:-$HOME/.local/share/p2p2027-docs}"
STATE_DIR="${TRIP_DOCS_STATE_DIR:-$HOME/.local/state/sync-trip-docs}"
# Read-only deploy key for expert-spoon (GitHub repo Settings -> Deploy keys).
# It can't push, or reach any other repo, so this unattended job never holds
# the personal key.
SSH_KEY="${TRIP_DOCS_SSH_KEY:-$HOME/.ssh/expert-spoon-deploy}"

DOCS=(trip-tracker.md budget.md)
# Published when present in the repo; also validated by trip_route.py.
OPTIONAL_DOCS=(waypoints.json)
ROUTE_TOOL="$SCRIPT_DIR/trip_route.py"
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
status=0

# Two kinds of failure, kept apart:
#   reject - the commit's CONTENT is invalid. Logged once; that commit is
#            never retried (a new commit is needed).
#   fail   - an OPERATIONAL error (git, disk). Logged; nothing is recorded,
#            so the next run retries the same commit.
# Both leave every previously published file untouched.
#
# Note: these functions run in `||` / `if` contexts, where bash ignores
# `set -e`, so every command that can fail is checked explicitly.
reject() {
    echo "$(ts) rejected ${commit:0:7}: $1"
    echo "$commit" >"$rejected_file" || echo "$(ts) failed: could not record rejection"
    status=1
}
fail() {
    echo "$(ts) failed ${commit:0:7}: $1 (will retry)"
    status=1
}

# Stage one document from $commit into a temp file in $PUBLISH_DIR and set
# STAGED_PATH. Returns 0 ok, 1 rejected, 2 operational failure.
stage() {
    local doc="$1" entry mode type size tmp msg rc
    if ! entry="$(git -C "$REPO" ls-tree "$commit" -- "$doc")"; then
        fail "git ls-tree $doc"; return 2
    fi
    read -r mode type _ _ <<<"$entry" || true
    if [ "${mode:-}" != "100644" ] || [ "${type:-}" != "blob" ]; then
        reject "$doc is missing or not a regular file (mode '${mode:-none}')"; return 1
    fi
    if ! size="$(git -C "$REPO" cat-file -s "$commit:$doc")" || ! [[ "$size" =~ ^[0-9]+$ ]]; then
        fail "git cat-file -s $doc"; return 2
    fi
    if [ "$size" -gt "$MAX_BYTES" ]; then
        reject "$doc is $size bytes (limit $MAX_BYTES)"; return 1
    fi
    if ! tmp="$(mktemp "$PUBLISH_DIR/.$doc.XXXXXX")"; then
        fail "mktemp for $doc"; return 2
    fi
    staged+=("$tmp")
    if ! git -C "$REPO" cat-file blob "$commit:$doc" >"$tmp"; then
        fail "git cat-file blob $doc"; return 2
    fi
    # The copy must be exactly the blob git reported: catches a short write.
    if [ "$(stat -c %s "$tmp" 2>/dev/null)" != "$size" ]; then
        fail "$doc copy is incomplete"; return 2
    fi
    if ! iconv -f UTF-8 -t UTF-8 "$tmp" >/dev/null 2>&1; then
        reject "$doc is not valid UTF-8"; return 1
    fi
    if [ "$doc" = "waypoints.json" ]; then
        rc=0
        msg="$(python3 -I "$ROUTE_TOOL" validate "$tmp" 2>&1)" || rc=$?
        if [ "$rc" -eq 1 ]; then
            reject "waypoints.json: ${msg:0:300}"; return 1
        elif [ "$rc" -ne 0 ]; then
            fail "waypoints validator exited $rc: ${msg:0:200}"; return 2
        fi
    fi
    STAGED_PATH="$tmp"
}

# Validate every document before publishing any, so they stay in step.
publish() {
    local doc i entry
    local -a names=() paths=()
    for f in "$last_file" "$rejected_file"; do
        if [ -f "$f" ] && [ "$(cat "$f")" = "$commit" ]; then
            return 0
        fi
    done
    for doc in "${DOCS[@]}"; do
        stage "$doc" || return 0
        names+=("$doc"); paths+=("$STAGED_PATH")
    done
    # Optional documents: publish if present, withdraw if removed.
    for doc in "${OPTIONAL_DOCS[@]}"; do
        if ! entry="$(git -C "$REPO" ls-tree "$commit" -- "$doc")"; then
            fail "git ls-tree $doc"; return 0
        fi
        if [ -z "$entry" ]; then
            names+=("$doc"); paths+=("")
            continue
        fi
        stage "$doc" || return 0
        names+=("$doc"); paths+=("$STAGED_PATH")
    done
    # Swap in each copy with an atomic rename; mktemp files are already mode
    # 600. A rename failure here can leave a mix of old and new files, so the
    # commit is not recorded and the next run publishes it again in full.
    for i in "${!names[@]}"; do
        if [ -n "${paths[$i]}" ]; then
            mv -f "${paths[$i]}" "$PUBLISH_DIR/${names[$i]}" \
                || { fail "publishing ${names[$i]}"; return 0; }
        else
            rm -f "$PUBLISH_DIR/${names[$i]}" \
                || { fail "withdrawing ${names[$i]}"; return 0; }
        fi
    done
    staged=()
    if ! echo "$commit" >"$last_file"; then
        fail "recording the published commit"; return 0
    fi
    # Commit hash only: commit messages are repo-controlled text.
    echo "$(ts) published ${commit:0:7}"
}

staged=()
cleanup() { rm -f "${staged[@]}"; }
trap cleanup EXIT
publish

# Driving routes for the map. Runs every time, not just on a new commit, so a
# failed OSRM request is retried (the tool rate-limits its own retries and
# does nothing when the route is already complete).
if [ -f "$PUBLISH_DIR/waypoints.json" ]; then
    timeout --kill-after=10s 300s python3 -I "$ROUTE_TOOL" route \
        "$PUBLISH_DIR/waypoints.json" "$PUBLISH_DIR/route.json" "$STATE_DIR" || status=1
else
    rm -f "$PUBLISH_DIR/route.json"
fi
exit "$status"
