"""Loopback-only JSON test transport for native client development, never a public server."""

import contextlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

from .engine import Problem
from .gateway import Gateway
from .ids import new_id

PREFIX = "/api/preview-02"
LIMIT = 256 * 1024


def _distinct(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate field")
    return values


def _invalid_number(value):
    raise ValueError("expected finite JSON numbers")


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, format, *args):
        # Never log a client-supplied URL, headers, credentials, or synthetic drafts.
        pass

    def _request(self):
        server = cast(PreviewServer, self.server)
        hosts = self.headers.get_all("Host", [])
        port = server.server_port
        if len(hosts) != 1 or hosts[0] not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise Problem(400, "bad-host")
        if any(
            k in self.headers for k in ("Authorization", "Cookie", "Origin", "Transfer-Encoding")
        ):
            raise Problem(400, "preview-only")
        if self.command == "GET" and self.path == "/info":
            return 200, {
                "mode": "mock",
                "instance_id": server.preview_id,
                "api_versions": ["preview-02"],
                "server_version": "0.2.0-preview",
            }
        if not self.path.startswith(PREFIX + "/") or self.requestline.split()[1] != self.path:
            raise Problem(404, "not-found")
        users = self.headers.get_all("X-Preview-Account", [])
        if len(users) != 1:
            raise Problem(401, "unauthorized")
        body = None
        if self.command != "GET":
            if self.headers.get_content_type() != "application/json":
                raise Problem(415, "unsupported-media-type")
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
                raise Problem(400, "bad-request")
            if len(lengths[0]) > 8 or int(lengths[0]) > LIMIT:
                raise Problem(413, "content-too-large")
            data = self.rfile.read(int(lengths[0]))
            if len(data) != int(lengths[0]):
                raise Problem(400, "bad-request")
            try:
                body = json.loads(
                    data.decode("utf-8"),
                    object_pairs_hook=_distinct,
                    parse_constant=_invalid_number,
                )
                json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
            except (ValueError, RecursionError):
                raise Problem(400, "invalid-json") from None
            if not isinstance(body, dict):
                raise Problem(422, "validation-error")
        return server.gateway.dispatch(users[0], self.command, self.path[len(PREFIX) :], body)

    def handle_preview(self):
        try:
            status, result = self._request()
        except Problem as exc:
            status = exc.status
            result = {
                "status": status,
                "title": "预览请求未完成",
                "type": "https://example.com/problems/" + exc.code,
            }
        except (TimeoutError, ConnectionError):
            return
        except Exception:
            status = 500
            result = {
                "status": 500,
                "title": "预览服务内部错误",
                "type": "https://example.com/problems/internal-error",
            }
        data = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header(
            "Content-Type", "application/json" if status < 400 else "application/problem+json"
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_PUT = do_POST = handle_preview


class PreviewServer(ThreadingHTTPServer):
    def __init__(self, port=0):
        self.preview_id = new_id()
        self.gateway = Gateway()
        super().__init__(("127.0.0.1", port), Handler)


def serve(port):
    if not 0 <= port <= 65535:
        raise ValueError("invalid port")
    with PreviewServer(port) as server:
        print(
            f"MOCK only: http://127.0.0.1:{server.server_port}{PREFIX} | Ctrl+C to stop", flush=True
        )
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
