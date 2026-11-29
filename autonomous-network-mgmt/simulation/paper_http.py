"""Small JSON/HTTP transport shared by the two paper simulation processes and ENI."""

import json
import math
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class ApiError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def mapping(value, name):
    if not isinstance(value, dict):
        raise ApiError(f"{name} must be a JSON object")
    return value


def identifier(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ApiError(f"{name} must be a nonempty string")
    return value


def integer(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise ApiError(f"{name} must be an integer >= {minimum}")
    return value


def number(value, name):
    if type(value) not in (float, int):
        raise ApiError(f"{name} must be a finite nonnegative number")
    try:
        valid = math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    if not valid:
        raise ApiError(f"{name} must be a finite nonnegative number")
    return value


def json_text(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def make_server(host, port, health, post):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def respond(self, status, result):
            body = json_text(result).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self.respond(200, health)
            else:
                self.respond(404, {"error": "unknown endpoint"})

        def do_POST(self):
            try:
                try:
                    length = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    raise ApiError("Content-Length required", 411)
                if length < 0 or length > 8 * 1024 * 1024:
                    self.close_connection = True
                    raise ApiError("body is outside the supported size", 413)
                try:
                    payload = json.loads(self.rfile.read(length))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise ApiError("invalid JSON")
                result = post(self.path, mapping(payload, "request"))
                status = 200
            except ApiError as exc:
                status, result = exc.status, {"error": str(exc)}
            except Exception:
                traceback.print_exc(file=sys.stderr)
                status, result = 500, {"error": "internal error"}
            try:
                self.respond(status, result)
            except (BrokenPipeError, ConnectionResetError):
                # The request can already be durable when its HTTP acknowledgement is lost.
                self.close_connection = True

        def log_message(self, *_args):
            pass

    return ThreadingHTTPServer((host, port), Handler)
