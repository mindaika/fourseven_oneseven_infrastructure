"""trip-api: serves the P2P2027 trip documents to allowlisted Auth0 users.

The documents come from the private expert-spoon repo. The host's
sync-trip-docs.sh cron job validates them and copies just the published files
into a directory bind-mounted read-only at TRIP_DOCS_DIR; the repo itself is
never mounted. They are read per request, so a publish needs no rebuild or
restart, and nothing from them is compiled into the public JavaScript bundle.
"""
from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from flask import Flask, Response, abort, jsonify

from .auth import AuthError, requires_auth

# URL name -> (published file, media type). A fixed map, so a request can
# never name an arbitrary path. waypoints/status/route feed the map page and
# are generated on the host from the tracker (trip_tracker.py, trip_route.py).
DOCS = {
    "tracker": ("trip-tracker.md", "text/markdown"),
    "budget": ("budget.md", "text/markdown"),
    "concord": ("concord.md", "text/markdown"),
    "waypoints": ("waypoints.json", "application/json"),
    "route": ("route.json", "application/json"),
    "status": ("waypoints-status.json", "application/json"),
}

# Same limit as infrastructure/scripts/sync-trip-docs.sh.
MAX_DOC_BYTES = 1024 * 1024

log = logging.getLogger("trip-api")


def _allowed_subs() -> frozenset[str]:
    raw = os.environ.get("TRIP_ALLOWED_SUBS", "")
    return frozenset(s.strip() for s in raw.split(",") if s.strip())


def _read_doc(path: Path) -> str | None:
    """The document's text, or None unless it is a regular file of sane size.

    The sync job already publishes only validated regular files; this is
    defence in depth. O_NOFOLLOW refuses a symlink at the final component, and
    fstat on the opened descriptor checks the file actually read.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:                      # missing, symlink (ELOOP), unreadable
        return None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_DOC_BYTES:
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as f:
        try:
            return f.read(MAX_DOC_BYTES + 1).decode("utf-8")
        except UnicodeDecodeError:
            return None


def create_app() -> Flask:
    app = Flask(__name__)
    logging.basicConfig(level=logging.INFO)

    for var in ("AUTH0_DOMAIN", "AUTH0_AUDIENCE"):
        if not os.environ.get(var):
            raise RuntimeError(f"{var} is not set")
    docs_dir = Path(os.environ.get("TRIP_DOCS_DIR", "/data"))
    allowed = _allowed_subs()
    if not allowed:
        # Fail closed: with no allowlist every request is refused (and logged
        # with its sub, below, so the owner can find the id to add).
        log.warning("TRIP_ALLOWED_SUBS is empty; all document requests will be refused")

    @app.get("/api/health")
    def health():
        return jsonify(status="ok")

    @app.get("/api/docs/<name>")
    @requires_auth
    def doc(name: str, current_user: str | None = None):
        # Any Auth0 login gets a valid token; reading the trip needs to be on
        # the list as well.
        if current_user not in allowed:
            log.warning("Refused trip document %r to sub %r (not in TRIP_ALLOWED_SUBS)",
                        name, current_user)
            return jsonify(error="forbidden",
                           detail="This account is not allowed to read the trip documents."), 403
        if name not in DOCS:
            abort(404)
        filename, mimetype = DOCS[name]
        text = _read_doc(docs_dir / filename)
        if text is None:
            abort(404)
        return Response(text, mimetype=mimetype,
                        headers={"Cache-Control": "private, no-store"})

    @app.errorhandler(AuthError)
    def _auth_error(exc: AuthError):
        return jsonify(error="unauthorized", detail=exc.error), exc.status_code

    @app.errorhandler(404)
    def _not_found(_exc):
        return jsonify(error="not_found"), 404

    @app.errorhandler(500)
    def _server_error(_exc):
        return jsonify(error="internal_error"), 500

    return app
