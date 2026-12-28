#!/usr/bin/env python3
"""Loopback-only HTTP bridge for blood-mcp-http (Python 3.10+ stdlib only, python3 -I)."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import re
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

MAX_PAYLOAD_BYTES = 1_048_576
MAX_BACKEND_LINE_BYTES = 4_194_304
MAX_JSON_DEPTH = 128
SUBPROCESS_TIMEOUT_SEC = 10.0

_PATH_LIKE_RE = re.compile(r"(?:[A-Za-z]:)?(?:[/\\][^/\s\"']+){2,}")
_DIGITS_RE = re.compile(r"^[0-9]+$")


class WorkerUnavailableError(Exception):
    """Raised when the underlying Blood session worker fails or times out."""


def sanitize_error_text(msg: object) -> str:
    if not isinstance(msg, str) or not msg.strip():
        return "Service unavailable."
    clean = msg.replace("\r", " ").replace("\n", " ").strip()
    clean = _PATH_LIKE_RE.sub("[redacted]", clean)
    for forbidden in ("Traceback", 'File "', "os.environ"):
        if forbidden in clean:
            return "Internal bridge error."
    if len(clean) > 240:
        clean = clean[:237] + "..."
    return clean


def _reject_constant(token: str) -> None:
    raise ValueError(f"Non-RFC-8259 numeric constant rejected: {token}")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ValueError("Duplicate JSON object key rejected.")
        out[key] = val
    return out


def _check_json_depth(value: Any, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively reject JSON nesting deeper than max_depth (0-based root container)."""
    if not isinstance(value, (dict, list)):
        return
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"JSON nesting depth exceeds {max_depth}.")
        if isinstance(cur, dict):
            nxt = depth + 1
            for child in cur.values():
                if isinstance(child, (dict, list)):
                    stack.append((child, nxt))
        else:
            nxt = depth + 1
            for child in cur:
                if isinstance(child, (dict, list)):
                    stack.append((child, nxt))


def parse_strict_json_bytes(raw: bytes) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Invalid UTF-8 in JSON input.") from exc
    if not text.strip():
        raise ValueError("Empty JSON input.")
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_unique_keys,
            parse_constant=_reject_constant,
        )
    except RecursionError as exc:
        raise ValueError(f"JSON nesting depth exceeds {MAX_JSON_DEPTH}.") from exc
    _check_json_depth(parsed, MAX_JSON_DEPTH)
    return parsed


def validate_loopback_host(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if candidate not in ("127.0.0.1", "::1"):
        raise ValueError("Bridge host must be loopback literal 127.0.0.1 or ::1.")
    ip = ipaddress.ip_address(candidate)
    if not ip.is_loopback:
        raise ValueError("Bridge host must be loopback.")
    return ip


def default_bin_path() -> str:
    env_bin = os.environ.get("BLOOD_MCP_HTTP_BIN", "").strip()
    if env_bin:
        return env_bin
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(repo_root, "cli", "blood-mcp-http")


class BloodWorker:
    """Thread-safe persistent wrapper around `blood-mcp-http --session` with crash respawn."""

    def __init__(self, bin_path: str, timeout_sec: float = SUBPROCESS_TIMEOUT_SEC) -> None:
        self._bin_path = bin_path
        self._timeout_sec = timeout_sec
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._sel: selectors.BaseSelector | None = None
        self._rx_buf = bytearray()
        self._respawn_count = 0
        self._closed = False

    @property
    def respawn_count(self) -> int:
        with self._lock:
            return self._respawn_count

    def start(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._ensure_proc_locked(count_dead_as_respawn=False)
            except WorkerUnavailableError:
                pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._terminate_proc_locked(force_kill=False)

    def _terminate_proc_locked(self, force_kill: bool) -> None:
        sel = self._sel
        self._sel = None
        if sel is not None:
            try:
                sel.close()
            except OSError:
                pass
        proc = self._proc
        self._proc = None
        self._rx_buf.clear()
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        if force_kill:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=1.0)
            else:
                proc.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def _spawn_proc_locked(self) -> subprocess.Popen[bytes]:
        if not os.path.isfile(self._bin_path) or not os.access(self._bin_path, os.X_OK):
            raise WorkerUnavailableError("Protocol worker unavailable.")
        try:
            proc = subprocess.Popen(
                [self._bin_path, "--session"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={
                    "BLOOD_TOOLCHAIN_AUTO": "0",
                    "BLOOD_OFFLINE": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                bufsize=0,
            )
        except OSError as exc:
            raise WorkerUnavailableError("Failed to start protocol worker.") from exc
        self._proc = proc
        self._rx_buf.clear()
        if proc.stdout is not None:
            sel = selectors.DefaultSelector()
            sel.register(proc.stdout.fileno(), selectors.EVENT_READ)
            self._sel = sel
        return proc

    def _ensure_proc_locked(self, count_dead_as_respawn: bool = True) -> subprocess.Popen[bytes]:
        if self._closed:
            raise WorkerUnavailableError("Bridge is shutting down.")
        if self._proc is not None:
            if self._proc.poll() is None:
                return self._proc
            self._terminate_proc_locked(force_kill=False)
            if count_dead_as_respawn:
                self._respawn_count += 1
        return self._spawn_proc_locked()

    def _read_line_locked(self, proc: subprocess.Popen[bytes]) -> bytes:
        if proc.stdout is None:
            raise WorkerUnavailableError("Worker output stream unavailable.")
        fd = proc.stdout.fileno()
        sel = self._sel
        if sel is None:
            sel = selectors.DefaultSelector()
            sel.register(fd, selectors.EVENT_READ)
            self._sel = sel
        deadline = time.monotonic() + self._timeout_sec
        while True:
            nl_idx = self._rx_buf.find(b"\n")
            if nl_idx != -1:
                line = bytes(self._rx_buf[:nl_idx])
                del self._rx_buf[: nl_idx + 1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise TimeoutError("Worker read timed out.")
            events = sel.select(timeout=remaining)
            if not events:
                raise TimeoutError("Worker read timed out.")
            try:
                chunk = os.read(fd, 65536)
            except OSError as exc:
                raise WorkerUnavailableError("Worker read failed.") from exc
            if not chunk:
                raise WorkerUnavailableError("Worker exited unexpectedly.")
            self._rx_buf.extend(chunk)
            if len(self._rx_buf) > MAX_BACKEND_LINE_BYTES:
                raise WorkerUnavailableError("Worker response exceeded size limit.")

    def _recover_after_failure_locked(self, timed_out: bool) -> None:
        self._terminate_proc_locked(force_kill=timed_out)
        self._respawn_count += 1
        if not self._closed:
            try:
                self._spawn_proc_locked()
            except WorkerUnavailableError:
                pass

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            encoded = json.dumps(
                payload,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid JSON command payload.") from exc

        with self._lock:
            proc = self._ensure_proc_locked(count_dead_as_respawn=True)
            if proc.stdin is None:
                self._recover_after_failure_locked(timed_out=False)
                raise WorkerUnavailableError("Worker input stream unavailable.")

            try:
                proc.stdin.write(encoded + b"\n")
                proc.stdin.flush()
                raw_line = self._read_line_locked(proc)
            except TimeoutError as exc:
                self._recover_after_failure_locked(timed_out=True)
                raise WorkerUnavailableError("Protocol worker timed out.") from exc
            except (WorkerUnavailableError, OSError) as exc:
                self._recover_after_failure_locked(timed_out=False)
                raise WorkerUnavailableError("Protocol worker failed during request.") from exc

            try:
                parsed = parse_strict_json_bytes(raw_line)
            except ValueError as exc:
                self._recover_after_failure_locked(timed_out=False)
                raise WorkerUnavailableError("Protocol worker returned invalid JSON.") from exc

            if type(parsed) is not dict:
                self._recover_after_failure_locked(timed_out=False)
                raise WorkerUnavailableError("Protocol worker returned invalid envelope.")
            return parsed


def _clean_header_value(value: object) -> str:
    return str(value).replace("\r", "").replace("\n", "")


def _json_error_payload(code: int, message: str) -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": code, "message": sanitize_error_text(message)},
        },
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


class LoopbackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        worker: BloodWorker,
        address_family: socket.AddressFamily,
    ) -> None:
        self.address_family = address_family
        self.worker = worker
        super().__init__(server_address, request_handler_class)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self.worker.close()


class McpHttpBridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    server: LoopbackHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr access logging to keep stdout/stderr clean.
        return

    def _send_json_bytes(self, status: int, body: bytes, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-cache")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, _clean_header_value(v))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.wfile.flush()

    def _parse_and_read_body(self) -> tuple[str | None, tuple[int, int, str] | None]:
        """Validate Content-Length and read at most MAX_PAYLOAD_BYTES.

        Returns (body_str, None) on success, or (None, (http_status, rpc_code, detail)) on error.
        """
        if self.headers.get("Transfer-Encoding") is not None:
            return None, (400, -32600, "Transfer-Encoding is not supported; send Content-Length.")

        cl_values = self.headers.get_all("Content-Length") or []
        if len(cl_values) > 1:
            return None, (400, -32600, "Duplicate Content-Length headers rejected.")

        if not cl_values:
            if self.command == "POST":
                return None, (400, -32600, "Missing Content-Length header on POST.")
            return "", None

        raw_cl = cl_values[0].strip()
        if not _DIGITS_RE.match(raw_cl):
            return None, (400, -32600, "Invalid Content-Length header.")

        content_length = int(raw_cl)
        if content_length < 0:
            return None, (400, -32600, "Negative Content-Length rejected.")
        if content_length > MAX_PAYLOAD_BYTES:
            return None, (413, -32600, "Payload exceeds 1 MiB limit.")

        if content_length == 0:
            return "", None

        raw_body = self.rfile.read(min(content_length, MAX_PAYLOAD_BYTES + 1))
        if len(raw_body) > MAX_PAYLOAD_BYTES:
            return None, (413, -32600, "Payload exceeds 1 MiB limit.")
        if len(raw_body) != content_length:
            return None, (400, -32600, "Request body shorter than Content-Length.")

        try:
            body_text = raw_body.decode("utf-8")
        except UnicodeDecodeError:
            return None, (400, -32700, "Parse error: invalid UTF-8 in request body.")

        return body_text, None

    def _handle_any(self) -> None:
        if self.command == "GET" and self.path == "/healthz":
            payload = json.dumps(
                {"ok": True, "respawns": self.server.worker.respawn_count},
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            ).encode("utf-8")
            self._send_json_bytes(200, payload)
            return

        body_text, body_err = self._parse_and_read_body()
        if body_err is not None:
            http_status, rpc_code, detail = body_err
            self.close_connection = True
            self._send_json_bytes(http_status, _json_error_payload(rpc_code, detail))
            return

        headers_list = [
            {"name": _clean_header_value(name), "value": _clean_header_value(value)}
            for name, value in self.headers.items()
        ]

        remote_is_loopback = False
        try:
            client_ip = self.client_address[0]
            remote_is_loopback = ipaddress.ip_address(client_ip).is_loopback
        except (IndexError, ValueError):
            remote_is_loopback = False

        cmd = {
            "op": "http",
            "req": {
                "method": self.command,
                "path": self.path,
                "headers": headers_list,
                "body": body_text if body_text is not None else "",
                "now_ms": int(time.monotonic() * 1000),
                "remote_is_loopback": remote_is_loopback,
            },
        }

        try:
            envelope = self.server.worker.request(cmd)
        except WorkerUnavailableError as exc:
            self._send_json_bytes(503, _json_error_payload(-32000, str(exc)))
            return
        except ValueError:
            self._send_json_bytes(400, _json_error_payload(-32600, "Invalid HTTP request encoding."))
            return

        if not envelope.get("ok") or "response" not in envelope or type(envelope["response"]) is not dict:
            err_detail = envelope.get("error", "Protocol worker error.")
            self._send_json_bytes(503, _json_error_payload(-32000, str(err_detail)))
            return

        resp = envelope["response"]
        status = int(resp.get("status", 500))
        content_type = resp.get("content_type") or ""
        session_id = resp.get("session_id")
        proto_version = resp.get("protocol_version")
        resp_body = resp.get("body")
        body_bytes = resp_body.encode("utf-8") if isinstance(resp_body, str) else b""

        self.send_response(status)

        seen_lower: set[str] = set()
        raw_headers = resp.get("headers")
        if isinstance(raw_headers, list):
            for hdr in raw_headers:
                if not isinstance(hdr, dict):
                    continue
                name = _clean_header_value(hdr.get("name", "")).strip()
                value = _clean_header_value(hdr.get("value", ""))
                if not name:
                    continue
                lower = name.lower()
                if lower in ("content-length", "transfer-encoding"):
                    continue
                self.send_header(name, value)
                seen_lower.add(lower)

        if content_type and "content-type" not in seen_lower:
            self.send_header("Content-Type", _clean_header_value(content_type))
            seen_lower.add("content-type")

        if isinstance(session_id, str) and session_id and "mcp-session-id" not in seen_lower:
            self.send_header("Mcp-Session-Id", _clean_header_value(session_id))
            seen_lower.add("mcp-session-id")

        if isinstance(proto_version, str) and proto_version and "mcp-protocol-version" not in seen_lower:
            self.send_header("MCP-Protocol-Version", _clean_header_value(proto_version))
            seen_lower.add("mcp-protocol-version")

        if content_type == "text/event-stream" and "cache-control" not in seen_lower:
            self.send_header("Cache-Control", "no-cache")
            seen_lower.add("cache-control")

        if status != 204:
            self.send_header("Content-Length", str(len(body_bytes)))

        self.end_headers()
        if status != 204 and self.command != "HEAD" and body_bytes:
            self.wfile.write(body_bytes)
        self.wfile.flush()

    def do_GET(self) -> None:
        self._handle_any()

    def do_POST(self) -> None:
        self._handle_any()

    def do_DELETE(self) -> None:
        self._handle_any()

    def do_PUT(self) -> None:
        self._handle_any()

    def do_PATCH(self) -> None:
        self._handle_any()

    def do_OPTIONS(self) -> None:
        self._handle_any()

    def do_HEAD(self) -> None:
        self._handle_any()


def create_bridge_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    bin_path: str | None = None,
) -> LoopbackHTTPServer:
    ip = validate_loopback_host(host)
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    worker = BloodWorker(bin_path or default_bin_path())
    worker.start()
    try:
        return LoopbackHTTPServer((str(ip), port), McpHttpBridgeHandler, worker, family)
    except Exception:
        worker.close()
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Loopback HTTP bridge for blood-mcp-http.")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback IP to bind (127.0.0.1 or ::1).")
    parser.add_argument("--port", type=int, default=8765, help="TCP port to bind (0 for ephemeral).")
    parser.add_argument("--bin", default=None, help="Path to blood-mcp-http binary.")
    args = parser.parse_args(argv)

    if args.port < 0 or args.port > 65535:
        sys.stderr.write("Error: --port must be between 0 and 65535.\n")
        return 2

    try:
        server = create_bridge_server(host=args.host, port=args.port, bin_path=args.bin)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2
    except OSError as exc:
        sys.stderr.write(f"Error starting HTTP bridge: {sanitize_error_text(str(exc))}\n")
        return 1

    stop_event = threading.Event()

    def _request_shutdown(_signum: int, _frame: Any) -> None:
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _request_shutdown)
    signal.signal(signal.SIGTERM, _request_shutdown)

    bound_host, bound_port = server.server_address[0], server.server_address[1]
    fmt_host = f"[{bound_host}]" if ":" in bound_host else bound_host
    sys.stdout.write(f"listening on http://{fmt_host}:{bound_port}/mcp\n")
    sys.stdout.flush()

    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
