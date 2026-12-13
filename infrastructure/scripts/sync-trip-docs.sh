#!/bin/bash
# Pull the P2P2027 trip documents (github.com/mindaika/expert-spoon) so edits
# made on GitHub appear on the site. trip-api reads the files on every request,
# so a pull is all a change needs. Run from cron every 2 minutes; logs only
# when something changes or goes wrong.
#
# Never overwrites local work: skips (and logs) if the checkout is off main or
# has uncommitted changes, and only fast-forwards.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"
REPO="${TRIP_DOCS_REPO:-$SOURCE_DIR/expert-spoon}"   # override for testing
ts() { date '+%Y-%m-%d %H:%M:%S'; }

# One run at a time, if a fetch is ever slow.
exec 9>/tmp/sync-trip-docs.lock
flock -n 9 || exit 0

branch="$(git -C "$REPO" branch --show-current)"
if [ "$branch" != "main" ]; then
    echo "$(ts) skipped: expert-spoon is on '$branch', not main"
    exit 0
fi
if [ -n "$(git -C "$REPO" status --porcelain)" ]; then
    echo "$(ts) skipped: expert-spoon has uncommitted changes"
    exit 0
fi

git -C "$REPO" fetch -q origin main
before="$(git -C "$REPO" rev-parse HEAD)"
after="$(git -C "$REPO" rev-parse origin/main)"
[ "$before" = "$after" ] && exit 0

if git -C "$REPO" merge -q --ff-only origin/main; then
    echo "$(ts) updated $(git -C "$REPO" log -1 --format='%h %s')"
else
    echo "$(ts) failed: local main has diverged from origin/main; fix by hand"
    exit 1
fi
