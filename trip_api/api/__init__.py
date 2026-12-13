"""trip-api: serves the P2P2027 trip documents to allowlisted Auth0 users.

The documents live in the private expert-spoon repo, bind-mounted read-only at
TRIP_DOCS_DIR. They are read per request, so `git pull` there publishes an
edit without rebuilding the frontend or this image, and nothing from them is
ever compiled into the public JavaScript bundle.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from flask import Flask, Response, abort, jsonify

from .auth import AuthError, requires_auth

# URL name -> file in the repo. A fixed map, so a request can never name an
# arbitrary path (no traversal, no .git, no README).
DOCS = {
    "tracker": "trip-tracker.md",
    "budget": "budget.md",
}

log = logging.getLogger("trip-api")


def _allowed_subs() -> frozenset[str]:
    raw = os.environ.get("TRIP_ALLOWED_SUBS", "")
    return frozenset(s.strip() for s in raw.split(",") if s.strip())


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
        filename = DOCS.get(name)
        if filename is None:
            abort(404)
        try:
            text = (docs_dir / filename).read_text(encoding="utf-8")
        except FileNotFoundError:
            abort(404)
        return Response(text, mimetype="text/markdown",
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
