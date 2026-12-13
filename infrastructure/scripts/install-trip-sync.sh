#!/bin/bash
# Deploy the P2P2027 trip sync (sync-trip-docs.sh, trip_tracker.py,
# trip_route.py) from a MERGED commit into a versioned release folder, so cron
# never runs code from this development checkout.
#
#   install-trip-sync.sh            deploy origin/main
#   install-trip-sync.sh <commit>   deploy (or roll back to) an older commit;
#                                   it must already be part of origin/main
#   install-trip-sync.sh --list     show releases and which one is live
#
# Layout:  ~/.local/lib/trip-sync/releases/<time>-<commit>/   one per deploy
#          ~/.local/lib/trip-sync/current -> releases/...     what cron runs
#
# Each release runs its own test suite before `current` is switched (an
# atomic rename), and is checked against the live waypoints file. A failed
# deploy leaves the running release untouched. The newest KEEP releases are
# kept.

set -euo pipefail
umask 077

INFRA="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BASE="$HOME/.local/lib/trip-sync"
LIVE_WAYPOINTS="$HOME/.local/share/p2p2027-docs/waypoints.json"
KEEP=5
# Everything a release may contain. Older commits predate some of these
# (trip_tracker.py), so only the ones present in the commit are archived, and
# the release is then checked to contain every tool its own sync script runs.
FILES=(infrastructure/scripts/sync-trip-docs.sh
       infrastructure/scripts/trip_route.py
       infrastructure/scripts/trip_tracker.py
       infrastructure/scripts/tests)

mkdir -p "$BASE/releases"

if [ "${1:-}" = "--list" ]; then
    live="$(readlink "$BASE/current" 2>/dev/null || true)"
    for d in $(ls -1 "$BASE/releases" | sort); do
        mark=" "; [ "releases/$d" = "$live" ] && mark="*"
        echo "$mark $d  $(git -C "$INFRA" log -1 --format='%s' "$(cat "$BASE/releases/$d/COMMIT")" 2>/dev/null)"
    done
    exit 0
fi

git -C "$INFRA" fetch -q origin main
ref="${1:-origin/main}"
commit="$(git -C "$INFRA" rev-parse --verify -q "$ref^{commit}")" \
    || { echo "Unknown commit: $ref" >&2; exit 1; }
if ! git -C "$INFRA" merge-base --is-ancestor "$commit" origin/main; then
    echo "Refusing: ${commit:0:7} is not part of origin/main (merge it first)." >&2
    exit 1
fi

name="$(date +%Y%m%d-%H%M%S)-${commit:0:7}"
dest="$BASE/releases/$name"
mkdir "$dest"
deployed=0
trap '[ "$deployed" = 1 ] || rm -rf "$dest"' EXIT
present=()
for f in "${FILES[@]}"; do
    if [ -n "$(git -C "$INFRA" ls-tree --name-only "$commit" -- "$f")" ]; then present+=("$f"); fi
done
git -C "$INFRA" archive "$commit" "${present[@]}" | tar -x -C "$dest" --strip-components=2
echo "$commit" >"$dest/COMMIT"
[ -f "$dest/sync-trip-docs.sh" ] || { echo "${commit:0:7} has no sync-trip-docs.sh." >&2; exit 1; }
# Tools the sync script runs, e.g. TRACKER_TOOL="$SCRIPT_DIR/trip_tracker.py".
for tool in $(grep -oE '^[A-Z_]+_TOOL="\$SCRIPT_DIR/[A-Za-z0-9_.-]+"' "$dest/sync-trip-docs.sh" \
              | sed -E 's|.*/([^/"]+)"$|\1|'); do
    [ -f "$dest/$tool" ] || { echo "${commit:0:7}: sync-trip-docs.sh needs $tool, which isn't in the release." >&2; exit 1; }
done

echo "Testing ${commit:0:7} in $dest ..."
if ! (cd "$dest" && python3 -I -m unittest discover -s tests >"$dest/test.log" 2>&1); then
    echo "Tests failed; nothing deployed. Log:" >&2
    tail -20 "$dest/test.log" >&2
    exit 1
fi
if [ -f "$LIVE_WAYPOINTS" ] && ! msg="$(python3 -I "$dest/trip_route.py" validate "$LIVE_WAYPOINTS")"; then
    echo "The live waypoints.json fails this release's validator: $msg" >&2
    exit 1
fi
ln -sfn "releases/$name" "$BASE/.current.new"
mv -Tf "$BASE/.current.new" "$BASE/current"
deployed=1
echo "Live: $name ($(git -C "$INFRA" log -1 --format='%s' "$commit"))"

# Prune old releases, never the live one.
ls -1 "$BASE/releases" | sort | head -n -"$KEEP" | while read -r old; do
    [ "releases/$old" = "$(readlink "$BASE/current")" ] || rm -rf "$BASE/releases/$old"
done
