from __future__ import annotations

import http.client
import json
import socket
import threading
from urllib.parse import urlsplit

from .config import DrillError


class APIError(DrillError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


def with_model(data: dict, model: str | None) -> dict:
    return data if model is None else {**data, "model": model}


class APIClient:
    def __init__(self, base_url: str, token: str | None = None, timeout: int = 1200):
        parsed = urlsplit(base_url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise DrillError(
                "--server must be an HTTP(S) URL without credentials or query parameters"
            )
        self.url = base_url.rstrip("/")
        self.parsed, self.token, self.timeout = parsed, token, timeout
        self._lock = threading.Lock()
        self._connections: set[http.client.HTTPConnection] = set()
        self._sockets: set[socket.socket] = set()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for active_socket in self._sockets:
                try:
                    active_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            for connection in self._connections:
                connection.close()

    def request(self, method: str, path: str, data: dict | None = None) -> dict:
        connection_class = (
            http.client.HTTPSConnection
            if self.parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_class(
            self.parsed.hostname, self.parsed.port, timeout=min(10, self.timeout)
        )
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        body = None
        if data is not None:
            try:
                body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (UnicodeError, ValueError) as exc:
                raise DrillError(f"Cannot encode API request: {exc}") from exc
            headers["Content-Type"] = "application/json"
        with self._lock:
            if self._closed:
                raise DrillError("API client closed")
            self._connections.add(connection)
        active_socket = None
        try:
            connection.connect()
            with self._lock:
                if self._closed:
                    raise DrillError("API client closed")
                active_socket = connection.sock
                active_socket.settimeout(self.timeout)
                self._sockets.add(active_socket)
            connection.request(method, self.parsed.path.rstrip("/") + path, body, headers)
            response = connection.getresponse()
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise DrillError("API response exceeds 2 MiB")
            try:
                payload = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise DrillError("The server did not return JSON") from exc
            if not isinstance(payload, dict):
                raise DrillError("The server response must be a JSON object")
            if response.status >= 400:
                error = payload.get("error", {})
                if not isinstance(error, dict):
                    raise DrillError(f"HTTP {response.status}: malformed server error response")
                raise APIError(
                    response.status,
                    error.get("code", "http_error"),
                    error.get("message", f"HTTP {response.status}"),
                )
            return payload
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise DrillError(f"API request failed: {exc}") from exc
        finally:
            with self._lock:
                self._connections.discard(connection)
                if active_socket:
                    self._sockets.discard(active_socket)
            connection.close()

    def metadata(self) -> dict:
        result = self.request("GET", "/v1/settings")
        if result.get("api_version") != 1:
            raise DrillError("The server uses an unsupported API version")
        timeout = result.get("request_timeout")
        if type(timeout) is not int or not 1 <= timeout <= 86400:
            raise DrillError("Server request_timeout must be an integer from 1 to 86400 seconds")
        self.timeout = timeout
        return result

    def next_question(
        self, mode="mixed", topic="all", project="all", exclude=None, model=None, card_id=None
    ) -> dict:
        data = {"mode": mode, "topic": topic, "project": project, "exclude": exclude}
        if card_id is not None:
            data["card_id"] = card_id
        return self.request("POST", "/v1/questions", with_model(data, model))

    def reveal(self, question_id: str, answer: str | None = None) -> dict:
        data = {} if answer is None else {"answer": answer}
        return self.request("POST", f"/v1/questions/{question_id}/reveal", data)

    def assess(self, question_id: str, answer: str, model: str | None = None) -> dict:
        return self.request(
            "POST", f"/v1/questions/{question_id}/answers", with_model({"answer": answer}, model)
        )

    def ask_follow_up(self, question_id: str, question: str, model: str | None = None) -> dict:
        return self.request(
            "POST",
            f"/v1/questions/{question_id}/follow-ups",
            with_model({"question": question}, model),
        )

    def rate(self, question_id: str, rating: str, answer: str) -> dict:
        return self.request(
            "POST", f"/v1/questions/{question_id}/reviews", {"rating": rating, "answer": answer}
        )

    def history(self) -> dict:
        return self.request("GET", "/v1/history")

    def question(self, question_id: str) -> dict:
        return self.request("GET", f"/v1/questions/{question_id}")

    def stats(self) -> dict:
        return self.request("GET", "/v1/stats")
