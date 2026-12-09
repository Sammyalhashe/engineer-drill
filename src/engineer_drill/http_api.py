from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .config import DrillError
from .service import ServiceError, StudyService

MAX_BODY = 128 * 1024
MAX_IMAGE_BODY = 2 * 1024 * 1024
LOGGER = logging.getLogger(__name__)


def log_path(target: str) -> str:
    """Log known routes without query strings or arbitrary client-supplied text."""
    try:
        path = urlsplit(target).path.rstrip("/") or "/"
    except ValueError:
        return "<invalid>"
    if path in {"/health", "/v1/settings", "/v1/stats", "/v1/history", "/v1/questions"}:
        return path
    parts = path.strip("/").split("/")
    if len(parts) in (3, 4) and parts[:2] == ["v1", "questions"]:
        if len(parts) == 3:
            return "/v1/questions/{id}"
        if parts[3] in {"answers", "reveal", "reviews", "follow-ups", "transcribe"}:
            return "/v1/questions/{id}/" + parts[3]
    return "<unknown>"


def make_server(
    service: StudyService,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str | None = None,
    allow_unauthenticated: bool = False,
) -> ThreadingHTTPServer:
    if host == "localhost":
        host = "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise DrillError("API bind host must be an IP address or localhost") from exc
    if not address.is_loopback and not token and not allow_unauthenticated:
        raise DrillError(
            "Set ENGINEER_DRILL_API_TOKEN (or --token-env), or pass --allow-unauthenticated,"
            " before binding beyond loopback"
        )

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *args) -> None:
            # The base handler logs raw request lines and error messages. Use
            # the structured hooks below instead, including for rejected requests.
            pass

        def log_fields(self) -> tuple[str, str, str]:
            method = (
                self.command
                if self.command
                in {"GET", "POST", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"}
                else "OTHER"
            )
            return self.request_id, method, log_path(self.path)

        def log_request(self, code="-", size="-") -> None:
            self.response_status = code

        def parse_request(self) -> bool:
            valid = super().parse_request()
            if valid:
                LOGGER.info(
                    "request_started request_id=%s method=%s path=%s peer=%s",
                    *self.log_fields(),
                    self.client_address[0],
                )
            return valid

        def handle_one_request(self) -> None:
            started = time.monotonic()
            self.request_id = uuid.uuid4().hex[:12]
            self.requestline, self.path, self.command = "", "", None
            self.response_status = None
            self.error_code, self.error_type = "-", "-"
            try:
                super().handle_one_request()
            finally:
                if self.requestline or self.response_status is not None:
                    level = logging.INFO
                    if isinstance(self.response_status, int):
                        if self.response_status >= 500:
                            level = logging.ERROR
                        elif self.response_status >= 400:
                            level = logging.WARNING
                    LOGGER.log(
                        level,
                        "request_completed request_id=%s method=%s path=%s status=%s "
                        "duration_ms=%.1f error=%s error_type=%s",
                        *self.log_fields(),
                        self.response_status or "disconnected",
                        (time.monotonic() - started) * 1000,
                        self.error_code,
                        self.error_type,
                    )

        def respond(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            if status == 503:
                self.send_header("Retry-After", "1")
            if status == 405:
                self.send_header("Allow", "GET, POST")
            self.end_headers()
            self.wfile.write(body)

        def handle_api(self) -> None:
            try:
                if self.command not in ("GET", "POST"):
                    raise ServiceError(405, "method_not_allowed", "Use GET or POST")
                if token and not hmac.compare_digest(
                    self.headers.get("Authorization", "").encode("utf-8"),
                    ("Bearer " + token).encode("utf-8"),
                ):
                    raise ServiceError(401, "unauthorized", "A valid bearer token is required")
                if (
                    not token
                    and address.is_loopback
                    and urlsplit("http://" + self.headers.get("Host", "")).hostname
                    not in {"localhost", "127.0.0.1", "::1"}
                ):
                    raise ServiceError(403, "host_rejected", "Host must name the loopback API")
                # Browser forms cannot trigger a model call against a local API.
                # CLI/TUI clients send JSON; CORS is deliberately not enabled.
                if self.headers.get("Origin"):
                    raise ServiceError(403, "origin_rejected", "Browser origins are not enabled")
                parsed = urlsplit(self.path)
                if parsed.query or parsed.fragment:
                    raise ServiceError(
                        400, "invalid_request", "Pass filters as a JSON request body"
                    )
                data = {}
                if self.command == "POST":
                    if self.headers.get_content_type() != "application/json":
                        raise ServiceError(
                            415, "unsupported_media_type", "Use Content-Type: application/json"
                        )
                    if self.headers.get("Transfer-Encoding"):
                        raise ServiceError(
                            400, "invalid_request", "Chunked request bodies are not supported"
                        )
                    try:
                        length = int(self.headers.get("Content-Length", "-1"))
                    except ValueError as exc:
                        raise ServiceError(
                            400, "invalid_request", "Invalid Content-Length"
                        ) from exc
                    if length < 0:
                        raise ServiceError(411, "length_required", "Content-Length is required")
                    limit = MAX_IMAGE_BODY if self.path.endswith("/transcribe") else MAX_BODY
                    if length > limit:
                        raise ServiceError(
                            413, "body_too_large", f"Request body exceeds {limit // 1024} KiB"
                        )
                    body = self.rfile.read(length)
                    if len(body) != length:
                        raise ServiceError(400, "invalid_request", "Incomplete request body")
                    try:
                        data = json.loads(body.decode("utf-8"))
                    except (UnicodeError, ValueError) as exc:
                        raise ServiceError(
                            400, "invalid_json", "Expected a UTF-8 JSON object"
                        ) from exc
                    if not isinstance(data, dict):
                        raise ServiceError(400, "invalid_json", "Expected a JSON object")
                payload = service.dispatch(self.command, parsed.path.rstrip("/") or "/", data)
                self.respond(200, payload)
            except ServiceError as exc:
                self.error_code = exc.code
                self.respond(exc.status, {"error": {"code": exc.code, "message": str(exc)}})
            except DrillError as exc:
                self.error_code, self.error_type = "study_error", type(exc).__name__
                self.respond(502, {"error": {"code": "study_error", "message": str(exc)}})
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.error_code = "connection_closed"
            except Exception as exc:
                # Exception messages/tracebacks may contain learner or adapter
                # output. Keep the error category, never the private content.
                self.error_code, self.error_type = "internal_error", type(exc).__name__
                self.respond(
                    500, {"error": {"code": "internal_error", "message": "Internal service error"}}
                )

        do_GET = handle_api
        do_POST = handle_api
        do_PUT = handle_api
        do_PATCH = handle_api
        do_DELETE = handle_api
        do_OPTIONS = handle_api

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        daemon_threads = True

        def handle_error(self, request, client_address) -> None:
            # Disconnects are expected when a TUI cancels its current request.
            LOGGER.debug("connection_closed peer=%s", client_address[0])

    return Server((host, port), Handler)


class RunningServer:
    """An embedded server owned by a local TUI, or a headless serve command."""

    def __init__(
        self,
        service: StudyService,
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
        allow_unauthenticated: bool = False,
    ):
        self.service = service
        self.server = make_server(service, host, port, token, allow_unauthenticated)
        host, port = self.server.server_address[:2]
        self.url = f"http://{'[' + host + ']' if ':' in host else host}:{port}"
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()

    def close(self) -> None:
        self.service.study.runner.cancel()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        # Wait for an in-flight operation to unwind before its caller closes DB.
        with self.service.lock:
            pass

    def __enter__(self) -> RunningServer:
        return self

    def __exit__(self, *_args) -> None:
        self.close()
