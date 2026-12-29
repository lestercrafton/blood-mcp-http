#!/usr/bin/env python3
"""Stdio MCP bridge for blood-mcp-http (Python 3.10+ stdlib only, run with python3 -I)."""

from __future__ import annotations

import collections
import json
import os
import re
import selectors
import subprocess
import sys
import time
from typing import Any

SERVER_NAME = "blood-mcp-http"
SERVER_VERSION = "0.3.0"
MAX_LINE_BYTES = 1_048_576
MAX_BACKEND_LINE_BYTES = 4_194_304
MAX_JSON_DEPTH = 128
RATE_LIMIT_MAX_CALLS = 60
RATE_LIMIT_WINDOW_SEC = 10.0
SUBPROCESS_TIMEOUT_SEC = 10.0
MAX_BATCH_DISPATCH = 64

SUPPORTED_PROTOCOL_VERSIONS = (
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION = "2025-11-25"

_PATH_LIKE_RE = re.compile(r"(?:[A-Za-z]:)?(?:[/\\][^/\s\"']+){2,}")

TOOLS: list[dict[str, Any]] = [
    {
        "name": "mcp_http_validate",
        "description": (
            "Validate an MCP Streamable HTTP request, strict RFC 8259 / JSON-RPC 2.0 payload, "
            "or JSON Schema instance using the pure Blood core engine."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["kind"],
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["http", "jsonrpc", "schema"],
                },
                "req": {"type": "object"},
                "protocol_version": {"type": "string"},
                "payload_json": {"type": "string"},
                "schema_json": {"type": "string"},
                "instance_json": {"type": "string"},
            },
        },
    },
    {
        "name": "mcp_http_dispatch",
        "description": (
            "Dispatch one or more inline HttpRequest objects through the persistent Blood "
            "Streamable HTTP engine (linear SessionLease/ResponsePermit) and return HttpResponses."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "req": {"type": "object"},
                "requests": {
                    "type": "array",
                    "items": {"type": "object"},
                    "minItems": 1,
                    "maxItems": MAX_BATCH_DISPATCH,
                },
                "reset_before": {"type": "boolean"},
            },
        },
    },
    {
        "name": "mcp_http_conformance",
        "description": (
            "Run the built-in Blood MCP Streamable HTTP self-conformance suite covering "
            "2025-03-26 through 2026-07-28 protocol, security, SSE, and task rules."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "reset_before": {"type": "boolean"},
            },
        },
    },
]

TOOL_NAMES = frozenset(tool["name"] for tool in TOOLS)


class SessionBackendError(Exception):
    """Sanitized backend failure safe to surface in MCP tool error text."""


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


def sanitize_error_text(msg: object) -> str:
    if not isinstance(msg, str) or not msg.strip():
        return "Request rejected."
    clean = msg.replace("\r", " ").replace("\n", " ").strip()
    clean = _PATH_LIKE_RE.sub("[redacted]", clean)
    for forbidden in ("Traceback", 'File "', "os.environ", "BLOOD_"):
        if forbidden in clean:
            return "Request failed due to internal validation error."
    if len(clean) > 240:
        clean = clean[:237] + "..."
    return clean


def read_bounded_line(stream: Any) -> tuple[bytes | None, bool]:
    """Read one newline-delimited line up to MAX_LINE_BYTES without unbounded buffering."""
    chunk = stream.readline(MAX_LINE_BYTES + 1)
    if not chunk:
        return None, False
    if not chunk.endswith(b"\n"):
        if len(chunk) > MAX_LINE_BYTES:
            while True:
                more = stream.readline(65536)
                if not more or more.endswith(b"\n"):
                    break
            return b"", True
        line = chunk[:-1] if chunk.endswith(b"\r") else chunk
        return line, False
    line = chunk[:-1]
    if line.endswith(b"\r"):
        line = line[:-1]
    if len(line) > MAX_LINE_BYTES:
        return b"", True
    return line, False


class SlidingWindowRateLimiter:
    def __init__(self, max_calls: int, window_sec: float) -> None:
        self._max_calls = max_calls
        self._window_sec = window_sec
        self._timestamps: collections.deque[float] = collections.deque()

    def allow(self) -> bool:
        now = time.monotonic()
        cutoff = now - self._window_sec
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
        if len(self._timestamps) >= self._max_calls:
            return False
        self._timestamps.append(now)
        return True


class BloodSessionClient:
    def __init__(self, bin_path: str | None = None) -> None:
        if bin_path:
            self._bin_path = bin_path
        else:
            env_bin = os.environ.get("BLOOD_MCP_HTTP_BIN", "").strip()
            if env_bin:
                self._bin_path = env_bin
            else:
                base_dir = os.path.dirname(os.path.abspath(__file__))
                self._bin_path = os.path.join(base_dir, "cli", "blood-mcp-http")
        self._proc: subprocess.Popen[bytes] | None = None
        self._rx_buf = bytearray()

    def close(self, force_kill: bool = False) -> None:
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

    def _spawn_proc(self) -> subprocess.Popen[bytes]:
        if not os.path.isfile(self._bin_path) or not os.access(self._bin_path, os.X_OK):
            raise SessionBackendError("Protocol backend unavailable.")
        try:
            self._proc = subprocess.Popen(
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
            raise SessionBackendError("Failed to start protocol backend.") from exc
        self._rx_buf.clear()
        return self._proc

    def _ensure_proc(self) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self.close()
        return self._spawn_proc()

    def _read_line(self, proc: subprocess.Popen[bytes], timeout_sec: float) -> bytes:
        if proc.stdout is None:
            raise SessionBackendError("Backend output stream unavailable.")
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + timeout_sec
        sel = selectors.DefaultSelector()
        sel.register(fd, selectors.EVENT_READ)
        try:
            while True:
                nl_idx = self._rx_buf.find(b"\n")
                if nl_idx != -1:
                    line = bytes(self._rx_buf[:nl_idx])
                    del self._rx_buf[: nl_idx + 1]
                    return line
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise TimeoutError("Protocol backend timed out.")
                events = sel.select(timeout=remaining)
                if not events:
                    raise TimeoutError("Protocol backend timed out.")
                try:
                    chunk = os.read(fd, 65536)
                except OSError as exc:
                    raise SessionBackendError("Protocol backend read failed.") from exc
                if not chunk:
                    raise SessionBackendError("Protocol backend exited unexpectedly.")
                self._rx_buf.extend(chunk)
                if len(self._rx_buf) > MAX_BACKEND_LINE_BYTES:
                    raise SessionBackendError("Protocol backend output exceeded size limit.")
        finally:
            sel.close()

    def _respawn_best_effort(self, force_kill: bool = False) -> None:
        self.close(force_kill=force_kill)
        try:
            self._spawn_proc()
        except SessionBackendError:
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
            raise SessionBackendError("Invalid JSON request payload.") from exc

        if len(encoded) > MAX_LINE_BYTES:
            raise SessionBackendError("Serialized request exceeds 1 MiB limit.")

        proc = self._ensure_proc()
        if proc.stdin is None:
            self._respawn_best_effort()
            raise SessionBackendError("Backend input stream unavailable.")

        try:
            proc.stdin.write(encoded + b"\n")
            proc.stdin.flush()
            resp_line = self._read_line(proc, SUBPROCESS_TIMEOUT_SEC)
        except TimeoutError as exc:
            self._respawn_best_effort(force_kill=True)
            raise SessionBackendError("Protocol backend timed out.") from exc
        except SessionBackendError:
            self._respawn_best_effort()
            raise
        except OSError as exc:
            self._respawn_best_effort()
            raise SessionBackendError("Protocol backend communication failed.") from exc

        try:
            resp = parse_strict_json_bytes(resp_line)
        except ValueError as exc:
            self._respawn_best_effort()
            raise SessionBackendError("Protocol backend returned invalid JSON.") from exc

        if type(resp) is not dict:
            self._respawn_best_effort()
            raise SessionBackendError("Protocol backend returned invalid envelope.")
        return resp


def _write_json_rpc(payload: dict[str, Any]) -> None:
    line = json.dumps(payload, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    sys.stdout.buffer.write(line.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def _rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": sanitize_error_text(message)},
    }


def _tool_error(message: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": sanitize_error_text(message)}],
        "isError": True,
    }


def _tool_success(result_obj: Any) -> dict[str, Any]:
    text = json.dumps(result_obj, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": False,
    }


def _handle_validate(arguments: dict[str, Any], client: BloodSessionClient) -> dict[str, Any]:
    allowed = {"kind", "req", "protocol_version", "payload_json", "schema_json", "instance_json"}
    if not set(arguments.keys()).issubset(allowed):
        return _tool_error("Unexpected parameter in mcp_http_validate arguments.")

    kind = arguments.get("kind")
    if kind == "schema":
        if set(arguments.keys()) != {"kind", "schema_json", "instance_json"}:
            return _tool_error("kind='schema' requires exactly 'schema_json' and 'instance_json'.")
        schema_json = arguments.get("schema_json")
        instance_json = arguments.get("instance_json")
        if type(schema_json) is not str or type(instance_json) is not str:
            return _tool_error("'schema_json' and 'instance_json' must be strings.")
        cmd: dict[str, Any] = {
            "op": "validate_schema",
            "schema_json": schema_json,
            "instance_json": instance_json,
        }
    elif kind == "jsonrpc":
        if set(arguments.keys()) != {"kind", "protocol_version", "payload_json"}:
            return _tool_error("kind='jsonrpc' requires exactly 'protocol_version' and 'payload_json'.")
        protocol_version = arguments.get("protocol_version")
        payload_json = arguments.get("payload_json")
        if type(protocol_version) is not str or type(payload_json) is not str:
            return _tool_error("'protocol_version' and 'payload_json' must be strings.")
        cmd = {
            "op": "validate_jsonrpc",
            "protocol_version": protocol_version,
            "payload_json": payload_json,
        }
    elif kind == "http":
        if set(arguments.keys()) != {"kind", "req"}:
            return _tool_error("kind='http' requires exactly 'req'.")
        req_obj = arguments.get("req")
        if type(req_obj) is not dict:
            return _tool_error("'req' must be a JSON object.")
        cmd = {"op": "http", "req": req_obj}
    else:
        return _tool_error("Invalid 'kind': expected 'http', 'jsonrpc', or 'schema'.")

    try:
        resp = client.request(cmd)
    except SessionBackendError as exc:
        return _tool_error(str(exc))

    exit_code = resp.get("exit_code")
    if exit_code not in (0, 1):
        return _tool_error(sanitize_error_text(resp.get("error", "Validation failed.")))

    if kind == "http":
        http_resp = resp.get("response")
        if type(http_resp) is not dict:
            return _tool_error("Invalid response envelope from backend.")
        status = int(http_resp.get("status", 500))
        return _tool_success({"ok": status < 400, "status": status, "response": http_resp})

    return _tool_success(resp)


def _handle_dispatch(arguments: dict[str, Any], client: BloodSessionClient) -> dict[str, Any]:
    allowed = {"req", "requests", "reset_before"}
    if not set(arguments.keys()).issubset(allowed):
        return _tool_error("Unexpected parameter in mcp_http_dispatch arguments.")

    reset_before = arguments.get("reset_before", False)
    if type(reset_before) is not bool:
        return _tool_error("'reset_before' must be a boolean.")

    has_req = "req" in arguments
    has_requests = "requests" in arguments
    if has_req == has_requests:
        return _tool_error("Provide exactly one of 'req' or 'requests'.")

    if has_req:
        req_obj = arguments.get("req")
        if type(req_obj) is not dict:
            return _tool_error("'req' must be a JSON object.")
        batch: list[dict[str, Any]] = [req_obj]
    else:
        raw_reqs = arguments.get("requests")
        if type(raw_reqs) is not list or not (1 <= len(raw_reqs) <= MAX_BATCH_DISPATCH):
            return _tool_error(f"'requests' must be an array of 1 to {MAX_BATCH_DISPATCH} objects.")
        for item in raw_reqs:
            if type(item) is not dict:
                return _tool_error("Every element in 'requests' must be a JSON object.")
        batch = raw_reqs

    try:
        if reset_before:
            reset_resp = client.request({"op": "reset"})
            if reset_resp.get("exit_code") != 0:
                return _tool_error(sanitize_error_text(reset_resp.get("error", "Session reset failed.")))

        responses: list[dict[str, Any]] = []
        for req_item in batch:
            resp = client.request({"op": "http", "req": req_item})
            if resp.get("exit_code") not in (0, 1) or type(resp.get("response")) is not dict:
                return _tool_error(sanitize_error_text(resp.get("error", "Dispatch failed.")))
            responses.append(resp["response"])
    except SessionBackendError as exc:
        return _tool_error(str(exc))

    if has_req:
        return _tool_success(responses[0])
    return _tool_success({"responses": responses})


def _handle_conformance(arguments: dict[str, Any], client: BloodSessionClient) -> dict[str, Any]:
    allowed = {"reset_before"}
    if not set(arguments.keys()).issubset(allowed):
        return _tool_error("Unexpected parameter in mcp_http_conformance arguments.")

    reset_before = arguments.get("reset_before", False)
    if type(reset_before) is not bool:
        return _tool_error("'reset_before' must be a boolean.")

    try:
        if reset_before:
            reset_resp = client.request({"op": "reset"})
            if reset_resp.get("exit_code") != 0:
                return _tool_error(sanitize_error_text(reset_resp.get("error", "Session reset failed.")))

        resp = client.request({"op": "conformance"})
    except SessionBackendError as exc:
        return _tool_error(str(exc))

    if resp.get("exit_code") not in (0, 1):
        return _tool_error(sanitize_error_text(resp.get("error", "Conformance run failed.")))

    summary = resp.get("summary", resp)
    return _tool_success(summary)


def _handle_tools_call(
    params: Any,
    limiter: SlidingWindowRateLimiter,
    client: BloodSessionClient,
) -> dict[str, Any]:
    if not limiter.allow():
        return _tool_error("Rate limit exceeded; retry later.")

    if type(params) is not dict:
        return _tool_error("Invalid tool call parameters.")

    tool_name = params.get("name")
    if type(tool_name) is not str or tool_name not in TOOL_NAMES:
        return _tool_error("Unknown tool requested.")

    arguments = params.get("arguments")
    if arguments is None and tool_name == "mcp_http_conformance":
        arguments = {}
    if type(arguments) is not dict:
        return _tool_error("Tool arguments must be a JSON object.")

    if tool_name == "mcp_http_validate":
        return _handle_validate(arguments, client)
    if tool_name == "mcp_http_dispatch":
        return _handle_dispatch(arguments, client)
    return _handle_conformance(arguments, client)


def _is_valid_rpc_id(val: Any) -> bool:
    return val is None or type(val) in (str, int)


def handle_request(
    req: Any,
    limiter: SlidingWindowRateLimiter,
    client: BloodSessionClient,
) -> dict[str, Any] | None:
    if type(req) is not dict:
        return _rpc_error(None, -32600, "Invalid Request: expected JSON object.")

    has_id = "id" in req
    req_id = req.get("id")
    if has_id and not _is_valid_rpc_id(req_id):
        return _rpc_error(None, -32600, "Invalid Request: invalid id.")

    if req.get("jsonrpc") != "2.0":
        return _rpc_error(req_id if has_id else None, -32600, "Invalid Request: jsonrpc must be '2.0'.")

    method = req.get("method")
    if type(method) is not str:
        return _rpc_error(req_id if has_id else None, -32600, "Invalid Request: method must be string.")

    if method == "notifications/initialized":
        if has_id and req_id is not None:
            return _rpc_result(req_id, {})
        return None

    if not has_id:
        return None

    if method == "initialize":
        params = req.get("params")
        client_proto = None
        if type(params) is dict:
            pv = params.get("protocolVersion")
            if type(pv) is str and pv in SUPPORTED_PROTOCOL_VERSIONS:
                client_proto = pv
        proto = client_proto or DEFAULT_PROTOCOL_VERSION
        return _rpc_result(
            req_id,
            {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )

    if method == "ping":
        return _rpc_result(req_id, {})

    if method == "tools/list":
        return _rpc_result(req_id, {"tools": TOOLS})

    if method == "tools/call":
        result = _handle_tools_call(req.get("params"), limiter, client)
        return _rpc_result(req_id, result)

    return _rpc_error(req_id, -32601, "Method not found.")


def main() -> int:
    limiter = SlidingWindowRateLimiter(RATE_LIMIT_MAX_CALLS, RATE_LIMIT_WINDOW_SEC)
    client = BloodSessionClient()
    try:
        while True:
            raw_line, oversized = read_bounded_line(sys.stdin.buffer)
            if raw_line is None:
                break
            if oversized:
                _write_json_rpc(
                    _rpc_error(None, -32600, "Invalid Request: line exceeds 1 MiB limit.")
                )
                continue
            if not raw_line.strip():
                continue

            try:
                req = parse_strict_json_bytes(raw_line)
            except (ValueError, RecursionError):
                _write_json_rpc(_rpc_error(None, -32700, "Parse error: invalid JSON."))
                continue

            try:
                resp = handle_request(req, limiter, client)
            except Exception:
                req_id = req.get("id") if type(req) is dict and _is_valid_rpc_id(req.get("id")) else None
                resp = _rpc_error(req_id, -32603, "Internal error.")

            if resp is not None:
                _write_json_rpc(resp)
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
