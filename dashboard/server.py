"""T7.1 dashboard HTTP server: thin adapter over :class:`DashboardApi`.

Uses the stdlib ``http.server`` (no new dependencies). ``GET /`` serves the
static SPA from ``dashboard/static/``; ``/api/v1/dashboard/*`` delegates to
the API facade. The server is a transport only — all routing, RBAC and
aggregation logic lives in :mod:`dashboard.api` and is unit-testable
without a socket.
"""

from __future__ import annotations

import json
import mimetypes
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .api import DashboardApi


def _is_loopback_origin(origin: str) -> bool:
    """True when *origin* is an http(s) URL whose host is a loopback name."""
    try:
        host = urlparse(origin).hostname
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def _is_allowed_origin(origin: str) -> bool:
    """True for loopback web origins and the Desktop app's ``dsh-app://`` origin.

    The Desktop renderer runs under the ``dsh-app://`` custom scheme (the
    ``SCHEME`` in ``apps/desktop/src/ipc.ts``); its Origin header is set by the
    browser and cannot be spoofed by ordinary web pages, so reflecting it keeps
    the dashboard local-only while letting the Tool Assets tab fetch.
    """
    if _is_loopback_origin(origin):
        return True
    try:
        scheme = urlparse(origin).scheme
    except ValueError:
        return False
    return scheme == "dsh-app"


STATIC_DIR = Path(__file__).parent / "static"


def _make_handler(api: DashboardApi):
    """Bind one API instance into a request-handler class."""

    class DashboardHandler(BaseHTTPRequestHandler):
        """Routes ``/api/v1/dashboard/*`` to the facade, else serves statics."""

        server_version = "ToolAssetDashboard/1.0"

        def _send(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            # Dashboard payloads are live aggregates and the static page is
            # unversioned; browser caching would show stale metrics after a fix.
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(payload)

        def _send_cors_headers(self) -> None:
            # Reflect the Desktop app's dsh-app:// origin and loopback web
            # origins so the dashboard stays local-only while the Tool Assets
            # tab can fetch.
            origin = self.headers.get("Origin")
            allowed = bool(origin) and _is_allowed_origin(origin)
            self._debug_log_request(origin, allowed)
            if allowed:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")

        def _debug_log_request(self, origin: object, allowed: bool) -> None:
            """TEMP diagnostic: record the Origin the GUI sends so CORS can be fixed."""
            try:
                line = "origin=%r allowed=%s path=%s ua=%r\n" % (
                    origin, allowed, self.path, self.headers.get("User-Agent"))
                with open(Path(__file__).parent / ".request-debug.log", "a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                pass

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            origin = self.headers.get("Origin")
            if origin and _is_allowed_origin(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_json(self, status: int, body: object) -> None:
            self._send(
                status,
                "application/json; charset=utf-8",
                json.dumps(body, ensure_ascii=False, default=str).encode("utf-8"),
            )

        def do_GET(self) -> None:  # noqa: N802 — stdlib hook name
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/"):
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                try:
                    response = api.handle("GET", parsed.path, query)
                except Exception as exc:  # noqa: BLE001 — HTTP boundary
                    self._send_json(
                        500,
                        {"error_code": "ERR_DASHBOARD_INTERNAL",
                         "message": f"{type(exc).__name__}: {exc}"},
                    )
                    return
                body = response.body
                if isinstance(body, (dict, list)):
                    self._send_json(response.status, body)
                else:
                    self._send(
                        response.status, response.content_type, str(body).encode("utf-8")
                    )
                return
            self._serve_static(parsed.path)

        def do_POST(self) -> None:  # noqa: N802 — stdlib hook name
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                self._send_json(400, {"error_code": "ERR_CALLER_INPUT_INVALID_ARG",
                                      "message": "invalid JSON body"})
                return
            if not parsed.path.startswith("/api/"):
                self._send_json(404, {"error_code": "ERR_DASHBOARD_ROUTE_NOT_FOUND",
                                      "message": f"no route: {parsed.path}"})
                return
            try:
                response = api.handle("POST", parsed.path, {}, body)
            except Exception as exc:  # noqa: BLE001 — HTTP boundary
                self._send_json(
                    500,
                    {"error_code": "ERR_DASHBOARD_INTERNAL",
                     "message": f"{type(exc).__name__}: {exc}"},
                )
                return
            self._send_json(response.status, response.body)

        def _serve_static(self, path: str) -> None:
            """Serve one file from the static directory (path-traversal safe)."""
            relative = path.lstrip("/") or "index.html"
            candidate = (STATIC_DIR / relative).resolve()
            root = STATIC_DIR.resolve()
            if not candidate.is_relative_to(root) or not candidate.is_file():
                # SPA fallback: unknown non-API paths render the shell.
                candidate = root / "index.html"
                if not candidate.is_file():
                    self._send(404, "text/plain; charset=utf-8", b"not found")
                    return
            content_type = (
                mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
            )
            if candidate.suffix == ".html":
                content_type = "text/html; charset=utf-8"
            elif candidate.suffix == ".js":
                content_type = "text/javascript; charset=utf-8"
            elif candidate.suffix == ".css":
                content_type = "text/css; charset=utf-8"
            self._send(
                200, content_type, candidate.read_bytes()
            )

        def log_message(self, format: str, *args) -> None:  # noqa: A002 — stdlib
            """Quiet by default (stderr only when DSH_DEBUG_DASHBOARD is set)."""
            import os

            if os.environ.get("DSH_DEBUG_DASHBOARD"):
                super().log_message(format, *args)

    return DashboardHandler


def serve(
    api: DashboardApi, host: str = "127.0.0.1", port: int = 8765
) -> ThreadingHTTPServer:
    """Create (but do not run) the dashboard server.

    :param api: the API facade to route ``/api/v1/dashboard/*`` through.
    :param host: bind address.
    :param port: bind port (``0`` picks an ephemeral port).
    :returns: the configured :class:`ThreadingHTTPServer` (caller runs it).
    """
    handler = _make_handler(api)
    return ThreadingHTTPServer((host, port), handler)


def _flag_value(args: list[str], flag: str, default: str) -> str:
    """Read one ``--flag value`` pair from *args*, falling back to *default*."""
    return args[args.index(flag) + 1] if flag in args else default


class _ThreadLocalStore:
    """Per-thread store facade for the threaded HTTP server.

    ``sqlite3`` connections are thread-bound by default; one store instance
    per requesting thread keeps the dashboard safe without changing the
    pipeline stores or sharing connections across request threads.
    """

    def __init__(self, factory) -> None:
        """Create the facade.

        :param factory: zero-argument callable building one store instance.
        """
        self._factory = factory
        self._local = threading.local()

    @property
    def _bound(self):
        """The calling thread's store instance (created on first use)."""
        store = getattr(self._local, "store", None)
        if store is None:
            store = self._factory()
            self._local.store = store
        return store

    def __getattr__(self, name: str):
        """Delegate any store method to the bound instance."""
        return getattr(self._bound, name)


def main(argv: list[str] | None = None) -> None:
    """CLI entry.

    Default: zero-state demo dashboard. ``--live`` serves the real registry:
    ``--data-dir`` picks the bridge data directory, ``--actor`` registers the
    dashboard user as MAINTAINER (sees everything), ``--port`` sets the bind
    port. The SPA actor input must match the registered actor.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    port = int(_flag_value(args, "--port", "8765"))
    from dashboard.api import DashboardApi, LiveDataSource, StaticDataSource
    from governance.audit import AuditWriter, SqliteAuditLog
    from governance.invocation_store import SqliteInvocationStore
    from governance.rbac import RoleBasedAccessControl
    from governance.review_store import SqliteReviewStore
    from governance.review_workbench import ReviewWorkbench

    rbac = RoleBasedAccessControl()
    if "--live" in args:
        root = Path(__file__).resolve().parents[1]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from bridge.dsh_bridge import resolve_data_dir
        from core.models import UserRole
        from registry.asset_store import SqliteAssetStore
        from registry.smoke_store import SqliteSmokeReportStore

        data_dir = resolve_data_dir(_flag_value(args, "--data-dir", ""))
        data_dir.mkdir(parents=True, exist_ok=True)
        asset_store = _ThreadLocalStore(lambda: SqliteAssetStore(data_dir / "registry.db"))
        smoke_store = _ThreadLocalStore(
            lambda: SqliteSmokeReportStore(str(data_dir / "smoke.db"))
        )
        actor = _flag_value(args, "--actor", "demo")
        rbac.register_user(actor, role=UserRole.MAINTAINER)
        audit_sink = SqliteAuditLog(data_dir / "audit_log.db")
        audit_writer = AuditWriter(audit_sink, batch_size=1)
        invocation_store = _ThreadLocalStore(
            lambda: SqliteInvocationStore(data_dir / "invocations.db")
        )
        review_store = SqliteReviewStore(data_dir / "reviews.db")
        workbench = ReviewWorkbench(
            review_store,
            rbac,
            asset_store=asset_store,
            audit_writer=audit_writer,
        )
        api = DashboardApi(
            LiveDataSource(
                asset_store,
                audit_writer=audit_writer,
                invocation_store=invocation_store,
                review_store=review_store,
                smoke_store=smoke_store,
                audit_sink=audit_sink,
            ),
            rbac,
            workbench=workbench,
            audit_writer=audit_writer,
        )
        print(f"live dashboard serving on http://127.0.0.1:{port} "
              f"(data: {data_dir}, actor: {actor})")
    else:
        rbac.register_user("demo", namespaces={"demo_ns"})
        api = DashboardApi(StaticDataSource(), rbac)
        print(f"dashboard serving on http://127.0.0.1:{port} (demo data)")
    server = serve(api, port=port)
    server.serve_forever()


if __name__ == "__main__":
    main()
