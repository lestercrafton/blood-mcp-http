#!/usr/bin/env python3
"""Python 3 stdlib baseline for MCP Streamable HTTP (100% parity with blood-mcp-http)."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import re
import signal
import socket
import sys
import threading
import time
from typing import Any

SCHEMA_VERSION = "blood-mcp-http/v1"
MAX_PAYLOAD_BYTES = 1_048_576
DEFAULT_RATE_LIMIT_MAX = 60
DEFAULT_RATE_LIMIT_WINDOW_MS = 10_000
MAX_SSE_HISTORY = 256
MAX_ALLOWED_TOOLS = 64
MAX_SESSIONS = 1024
MAX_TASKS_PER_SESSION = 256
MAX_SUBSCRIPTIONS_PER_SESSION = 64
MAX_SCHEMA_DEPTH = 128

PROTO_2025_03_26 = "2025-03-26"
PROTO_2025_06_18 = "2025-06-18"
PROTO_2025_11_25 = "2025-11-25"
PROTO_2026_07_28 = "2026-07-28"
SUPPORTED_VERSIONS = (
    PROTO_2026_07_28,
    PROTO_2025_11_25,
    PROTO_2025_06_18,
    PROTO_2025_03_26,
)

TASK_STATUSES = frozenset(
    {"submitted", "working", "input_required", "completed", "failed", "cancelled"}
)
TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "cancelled"})
VALID_TASK_TRANSITIONS = {
    "submitted": frozenset({"working", "input_required", "completed", "failed", "cancelled"}),
    "working": frozenset({"input_required", "completed", "failed", "cancelled"}),
    "input_required": frozenset({"working", "completed", "failed", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

JSONRPC_TOP_FIELDS = frozenset({"jsonrpc", "id", "method", "params", "result", "error"})
LISTEN_FIELDS = frozenset(
    {
        "toolsListChanged",
        "promptsListChanged",
        "resourcesListChanged",
        "resourceSubscriptions",
        "includeTasks",
        "_meta",
    }
)
HTTP_REQ_FIELDS = frozenset({"method", "path", "headers", "body", "now_ms", "remote_is_loopback"})
HTTP_HDR_FIELDS = frozenset({"name", "value"})
ENGINE_CFG_FIELDS = frozenset(
    {
        "allowed_origins",
        "allowed_hosts",
        "allow_delete_session",
        "max_payload_bytes",
        "rate_limit_max",
        "rate_limit_window_ms",
    }
)
DISPATCH_ENVELOPE_FIELDS = frozenset({"config", "requests"})
SESSION_CMD_FIELDS = frozenset(
    {
        "op",
        "req",
        "schema_json",
        "instance_json",
        "protocol_version",
        "payload_json",
        "session_id",
        "method",
        "params_json",
        "resource_uri",
        "task_id",
        "status",
        "detail",
    }
)

_DIGITS_RE = re.compile(r"^[0-9]+$")
_Q_RE = re.compile(r"^(?:1(?:\.0{1,3})?|0(?:\.[0-9]{1,3})?)$")


class ProtocolErr(Exception):
    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


class JsonRpcErr(Exception):
    def __init__(self, status: int, code: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


class SchemaErr(Exception):
    def __init__(self, detail: str, path: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.path = path


class CliInputErr(Exception):
    pass


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token}")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON key: {k}")
        out[k] = v
    return out


def _check_json_depth(value: Any, max_depth: int = MAX_SCHEMA_DEPTH) -> None:
    if not isinstance(value, (dict, list)):
        return
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"JSON nesting depth exceeds {max_depth}")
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


def parse_strict_json_str(text: str, max_bytes: int = MAX_PAYLOAD_BYTES) -> Any:
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) > max_bytes:
        raise ProtocolErr(413, "payload_too_large", f"payload size {len(raw_bytes)} exceeds limit {max_bytes}")
    if not text or not text.strip():
        raise ValueError("empty JSON input")
    try:
        parsed = json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_reject_constant)
    except RecursionError as exc:
        raise ValueError(f"JSON nesting depth exceeds {MAX_SCHEMA_DEPTH}") from exc
    _check_json_depth(parsed, MAX_SCHEMA_DEPTH)
    return parsed


def compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def negotiate_proto_version(requested: str) -> str:
    if requested in SUPPORTED_VERSIONS:
        return requested
    return PROTO_2025_11_25


def is_at_least_2025_06_18(ver: str) -> bool:
    return ver in (PROTO_2025_06_18, PROTO_2025_11_25, PROTO_2026_07_28)


def is_at_least_2025_11_25(ver: str) -> bool:
    return ver in (PROTO_2025_11_25, PROTO_2026_07_28)


def default_engine_config() -> dict[str, Any]:
    return {
        "allowed_origins": ["http://127.0.0.1", "http://localhost", "http://[::1]"],
        "allowed_hosts": ["127.0.0.1", "localhost", "[::1]"],
        "allow_delete_session": True,
        "max_payload_bytes": MAX_PAYLOAD_BYTES,
        "rate_limit_max": DEFAULT_RATE_LIMIT_MAX,
        "rate_limit_window_ms": DEFAULT_RATE_LIMIT_WINDOW_MS,
    }


def _count_utf8_scalars(s: str) -> int:
    return len(s)


def _is_json_integer(v: Any) -> bool:
    if type(v) is int:
        return True
    if type(v) is float:
        return math.isfinite(v) and math.trunc(v) == v
    return False


def _matches_single_type(val: Any, expected: str, path: str) -> bool:
    if expected == "null":
        return val is None
    if expected == "boolean":
        return type(val) is bool
    if expected == "string":
        return type(val) is str
    if expected == "array":
        return type(val) is list
    if expected == "object":
        return type(val) is dict
    if expected == "number":
        return (type(val) is int or (type(val) is float and math.isfinite(val))) and type(val) is not bool
    if expected == "integer":
        return _is_json_integer(val)
    raise SchemaErr(f"unsupported schema type: {expected}", path)


def _json_values_equal(a: Any, b: Any) -> bool:
    if type(a) is bool or type(b) is bool:
        return type(a) is bool and type(b) is bool and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_values_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_json_values_equal(a[k], b[k]) for k in a)
    return a == b


def validate_schema_obj(schema: Any, instance: Any, path: str = "", depth: int = 0) -> None:
    if depth > MAX_SCHEMA_DEPTH:
        raise SchemaErr("schema recursion depth exceeded", path)
    if type(schema) is bool:
        if not schema:
            raise SchemaErr("value rejected by false schema", path)
        return
    if type(schema) is not dict:
        raise SchemaErr("schema must be an object or boolean", path)

    if "type" in schema:
        t = schema["type"]
        if type(t) is str:
            if not _matches_single_type(instance, t, path):
                raise SchemaErr(f"expected type {t}", path)
        elif type(t) is list:
            matched = False
            for elem in t:
                if type(elem) is not str:
                    raise SchemaErr("type array elements must be strings", path)
                if _matches_single_type(instance, elem, path):
                    matched = True
            if not matched:
                raise SchemaErr("value does not match any allowed schema type", path)
        else:
            raise SchemaErr("schema type must be a string or array of strings", path)

    if "enum" in schema:
        enum_vals = schema["enum"]
        if type(enum_vals) is not list:
            raise SchemaErr("schema enum must be an array", path)
        if not any(_json_values_equal(instance, item) for item in enum_vals):
            raise SchemaErr("value is not in enum", path)

    if type(instance) is str:
        slen = _count_utf8_scalars(instance)
        if "minLength" in schema:
            ml = schema["minLength"]
            if type(ml) is not int or ml < 0:
                raise SchemaErr("minLength must be u64", path)
            if slen < ml:
                raise SchemaErr(f"string length {slen} is less than minLength {ml}", path)
        if "maxLength" in schema:
            xl = schema["maxLength"]
            if type(xl) is not int or xl < 0:
                raise SchemaErr("maxLength must be u64", path)
            if slen > xl:
                raise SchemaErr(f"string length {slen} exceeds maxLength {xl}", path)

    if (type(instance) is int or type(instance) is float) and type(instance) is not bool:
        if "minimum" in schema:
            mn = schema["minimum"]
            if type(mn) not in (int, float):
                raise SchemaErr("minimum must be number", path)
            if instance < mn:
                raise SchemaErr("number is less than minimum", path)
        if "maximum" in schema:
            mx = schema["maximum"]
            if type(mx) not in (int, float):
                raise SchemaErr("maximum must be number", path)
            if instance > mx:
                raise SchemaErr("number exceeds maximum", path)

    if type(instance) is list and "items" in schema:
        items_schema = schema["items"]
        for idx, elem in enumerate(instance):
            validate_schema_obj(items_schema, elem, f"{path}/{idx}", depth + 1)

    if type(instance) is dict:
        props = schema.get("properties")
        if props is not None and type(props) is not dict:
            raise SchemaErr("schema properties must be an object", path)
        add_props = schema.get("additionalProperties")
        for k, v in instance.items():
            child_path = f"{path}/{k}"
            if props is not None and k in props:
                validate_schema_obj(props[k], v, child_path, depth + 1)
            elif add_props is not None:
                if type(add_props) is bool:
                    if not add_props:
                        raise SchemaErr(f"additional property '{k}' is not allowed", child_path)
                elif type(add_props) is dict:
                    validate_schema_obj(add_props, v, child_path, depth + 1)
                else:
                    raise SchemaErr("additionalProperties must be a boolean or schema object", path)

        if "required" in schema:
            req_list = schema["required"]
            if type(req_list) is not list:
                raise SchemaErr("schema required must be an array", path)
            for req_name in req_list:
                if type(req_name) is not str:
                    raise SchemaErr("required items must be strings", path)
                if req_name not in instance:
                    raise SchemaErr(f"missing required property '{req_name}'", f"{path}/{req_name}")


def validate_schema_str(schema_json: str, instance_json: str) -> None:
    try:
        schema_obj = parse_strict_json_str(schema_json)
        inst_obj = parse_strict_json_str(instance_json)
    except ProtocolErr as exc:
        raise SchemaErr(exc.detail, "") from exc
    except ValueError as exc:
        raise SchemaErr(str(exc), "") from exc
    validate_schema_obj(schema_obj, inst_obj, "", 0)


def _get_headers_ci(headers: list[dict[str, str]], target: str) -> list[str]:
    tl = target.lower()
    return [h["value"] for h in headers if h["name"].lower() == tl]


def _get_single_header_ci(headers: list[dict[str, str]], target: str, dup_status: int) -> str | None:
    vals = _get_headers_ci(headers, target)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    raise ProtocolErr(dup_status, "duplicate_header", f"duplicate {target} header")


def _parse_port_strict(port_str: str) -> int | None:
    if not port_str or len(port_str) > 5 or not _DIGITS_RE.match(port_str):
        return None
    val = int(port_str)
    if val == 0 or val > 65535:
        return None
    return val


def _has_forbidden_authority_chars(s: str) -> bool:
    if not s:
        return True
    for ch in s:
        o = ord(ch)
        if o <= 32 or o == 127 or ch in "@/\\?#":
            return True
    return False


def _parse_authority_host_port(auth: str) -> tuple[str, int | None] | None:
    if _has_forbidden_authority_chars(auth):
        return None
    if auth.startswith("["):
        end_idx = auth.find("]")
        if end_idx <= 1:
            return None
        if "[" in auth[1:end_idx]:
            return None
        host_lower = auth[: end_idx + 1].lower()
        rest = auth[end_idx + 1 :]
        if not rest:
            return host_lower, None
        if not rest.startswith(":"):
            return None
        p = _parse_port_strict(rest[1:])
        if p is None:
            return None
        return host_lower, p
    if "]" in auth:
        return None
    colon_count = auth.count(":")
    if colon_count > 1:
        return None
    if colon_count == 1:
        ci = auth.index(":")
        if ci == 0:
            return None
        host_lower = auth[:ci].lower()
        p = _parse_port_strict(auth[ci + 1 :])
        if p is None:
            return None
        return host_lower, p
    return auth.lower(), None


def _validate_host_header(headers: list[dict[str, str]], config: dict[str, Any]) -> None:
    host_val = _get_single_header_ci(headers, "host", 403)
    if host_val is None:
        raise ProtocolErr(403, "missing_host", "Host header is required")
    parsed = _parse_authority_host_port(host_val)
    if parsed is None:
        raise ProtocolErr(403, "invalid_host", "invalid Host header authority")
    host_lower, port_opt = parsed
    full_host = f"{host_lower}:{port_opt}" if port_opt is not None else host_lower
    allowed_lower = [e.lower() for e in config["allowed_hosts"]]
    if host_lower not in allowed_lower and full_host not in allowed_lower:
        raise ProtocolErr(403, "forbidden_host", f"Host '{host_val}' is not in allowed_hosts")


def _validate_origin_header(headers: list[dict[str, str]], config: dict[str, Any]) -> None:
    origin_val = _get_single_header_ci(headers, "origin", 403)
    if origin_val is None:
        return
    if not origin_val or origin_val.lower() == "null":
        raise ProtocolErr(403, "forbidden_origin", "null or empty Origin header is forbidden")
    if "://" not in origin_val:
        raise ProtocolErr(403, "invalid_origin", "Origin must include scheme://authority")
    scheme, after = origin_val.split("://", 1)
    scheme_lower = scheme.lower()
    if scheme_lower not in ("http", "https"):
        raise ProtocolErr(403, "forbidden_origin_scheme", "unsupported Origin scheme")
    if "://" in after:
        raise ProtocolErr(403, "invalid_origin", "malformed Origin authority")
    parsed = _parse_authority_host_port(after)
    if parsed is None:
        raise ProtocolErr(403, "invalid_origin", "Origin authority contains forbidden characters or invalid port")
    host_lower, port_opt = parsed
    base_origin = f"{scheme_lower}://{host_lower}"
    full_origin = f"{base_origin}:{port_opt}" if port_opt is not None else base_origin
    allowed_lower = [e.lower() for e in config["allowed_origins"]]
    if base_origin not in allowed_lower and full_origin not in allowed_lower:
        raise ProtocolErr(403, "forbidden_origin", f"Origin '{origin_val}' is not allowed")


def _validate_content_length_and_size(headers: list[dict[str, str]], body_len: int, max_bytes: int) -> None:
    raw_cl = _get_single_header_ci(headers, "content-length", 400)
    if raw_cl is not None:
        trimmed = raw_cl.strip()
        if not trimmed:
            raise ProtocolErr(400, "invalid_content_length", "empty Content-Length header")
        if not _DIGITS_RE.match(trimmed):
            raise ProtocolErr(400, "invalid_content_length", "Content-Length must be a non-negative integer")
        cl_val = int(trimmed)
        if cl_val > max_bytes or body_len > max_bytes:
            sz = max(cl_val, body_len)
            raise ProtocolErr(413, "payload_too_large", f"payload size {sz} exceeds limit {max_bytes}")
        if cl_val != body_len:
            raise ProtocolErr(
                400,
                "content_length_mismatch",
                f"Content-Length {cl_val} does not match body length {body_len}",
            )
    else:
        if body_len > max_bytes:
            raise ProtocolErr(413, "payload_too_large", f"payload size {body_len} exceeds limit {max_bytes}")


def _validate_content_type_post(headers: list[dict[str, str]]) -> None:
    ct = _get_single_header_ci(headers, "content-type", 415)
    if ct is None:
        raise ProtocolErr(415, "unsupported_media_type", "Content-Type: application/json is required")
    parts = ct.split(";")
    if not parts:
        raise ProtocolErr(415, "unsupported_media_type", "missing Content-Type media type")
    if parts[0].strip().lower() != "application/json":
        raise ProtocolErr(415, "unsupported_media_type", "Content-Type must be application/json")
    for param in parts[1:]:
        p = param.strip()
        if not p:
            continue
        if "=" not in p:
            raise ProtocolErr(415, "unsupported_media_type", "invalid Content-Type parameter")
        pname, pval = p.split("=", 1)
        if pname.strip().lower() == "charset":
            pv = pval.strip()
            if len(pv) >= 2 and pv.startswith('"') and pv.endswith('"'):
                pv = pv[1:-1]
            if pv.lower() != "utf-8":
                raise ProtocolErr(415, "unsupported_charset", "Content-Type charset must be utf-8")


def _parse_q_value(raw_q: str) -> tuple[bool, bool] | None:
    q = raw_q.strip()
    if not _Q_RE.match(q):
        return None
    if q.startswith("1"):
        return True, True
    if q in ("0", "0.0", "0.00", "0.000"):
        return True, False
    return True, any(ch != "0" for ch in q[2:])


def _validate_accept_header(headers: list[dict[str, str]], method: str) -> None:
    accept_vals = _get_headers_ci(headers, "accept")
    if not accept_vals:
        raise ProtocolErr(406, "not_acceptable", "missing Accept header")
    has_json = False
    has_sse = False
    json_rejected = False
    sse_rejected = False

    for hv in accept_vals:
        for raw_item in hv.split(","):
            item = raw_item.strip()
            if not item:
                continue
            segs = item.split(";")
            media_range = segs[0].strip().lower()
            q_positive = True
            q_valid = True
            for seg in segs[1:]:
                param = seg.strip()
                if not param or "=" not in param:
                    continue
                pname, pval = param.split("=", 1)
                if pname.strip().lower() == "q":
                    parsed = _parse_q_value(pval)
                    if parsed is None:
                        q_valid = False
                    else:
                        _, q_positive = parsed
            if not q_valid:
                continue
            if media_range == "application/json":
                if q_positive:
                    if not json_rejected:
                        has_json = True
                else:
                    json_rejected = True
                    has_json = False
            elif media_range == "text/event-stream":
                if q_positive:
                    if not sse_rejected:
                        has_sse = True
                else:
                    sse_rejected = True
                    has_sse = False

    if method == "POST":
        if not (has_json and has_sse):
            raise ProtocolErr(
                406,
                "not_acceptable",
                "POST /mcp requires Accept with both application/json and text/event-stream (q > 0)",
            )
    elif method == "GET":
        if not has_sse:
            raise ProtocolErr(406, "not_acceptable", "GET /mcp requires Accept with text/event-stream (q > 0)")


def validate_http_security(req: dict[str, Any], config: dict[str, Any]) -> None:
    if req["path"] != "/mcp":
        raise ProtocolErr(404, "not_found", f"unknown endpoint path '{req['path']}'")
    method = req["method"]
    if method in ("POST", "GET"):
        pass
    elif method == "DELETE":
        if not config["allow_delete_session"]:
            raise ProtocolErr(405, "method_not_allowed", "DELETE /mcp is disabled")
    else:
        raise ProtocolErr(405, "method_not_allowed", f"method '{method}' is not allowed on /mcp")

    if not req["remote_is_loopback"]:
        raise ProtocolErr(403, "forbidden_remote", "non-loopback remote address is forbidden")

    _validate_host_header(req["headers"], config)
    _validate_origin_header(req["headers"], config)

    if method == "POST":
        body_len = len(req["body"].encode("utf-8"))
        _validate_content_length_and_size(req["headers"], body_len, config["max_payload_bytes"])
        _validate_content_type_post(req["headers"])
        _validate_accept_header(req["headers"], "POST")
    elif method == "GET":
        _validate_accept_header(req["headers"], "GET")


def _validate_protocol_version_header(headers: list[dict[str, str]], session_ver: str) -> None:
    v_str = _get_single_header_ci(headers, "mcp-protocol-version", 400)
    if v_str is not None:
        if v_str not in SUPPORTED_VERSIONS:
            raise ProtocolErr(400, "invalid_protocol_version", f"unsupported MCP-Protocol-Version '{v_str}'")
        if v_str != session_ver:
            raise ProtocolErr(
                400,
                "protocol_version_mismatch",
                f"MCP-Protocol-Version '{v_str}' does not match session version",
            )
    else:
        if is_at_least_2025_06_18(session_ver):
            raise ProtocolErr(
                400,
                "missing_protocol_version",
                "MCP-Protocol-Version header is required for >= 2025-06-18",
            )


def _validate_id_val(val: Any) -> Any:
    if type(val) is str:
        return val
    if type(val) is int:
        return val
    if type(val) is float:
        raise JsonRpcErr(400, -32600, "JSON-RPC id must not be a fractional float")
    raise JsonRpcErr(400, -32600, "JSON-RPC id must be a string or integer")


def _validate_jsonrpc_item(item: Any, in_batch: bool) -> dict[str, Any]:
    if type(item) is not dict:
        raise JsonRpcErr(400, -32600, "JSON-RPC item must be an object")
    for k in item.keys():
        if k not in JSONRPC_TOP_FIELDS:
            raise JsonRpcErr(400, -32600, f"unknown JSON-RPC top-level field: {k}")

    if "jsonrpc" not in item:
        raise JsonRpcErr(400, -32600, "missing required jsonrpc field")
    if type(item["jsonrpc"]) is not str:
        raise JsonRpcErr(400, -32600, "jsonrpc must be a string")
    if item["jsonrpc"] != "2.0":
        raise JsonRpcErr(400, -32600, "jsonrpc must be '2.0'")

    has_id = "id" in item
    id_val = _validate_id_val(item["id"]) if has_id else None

    has_method = "method" in item
    has_params = "params" in item
    has_result = "result" in item
    has_error = "error" in item

    if has_error and type(item["error"]) is not dict:
        raise JsonRpcErr(400, -32600, "JSON-RPC error field must be an object")

    if has_method:
        m = item["method"]
        if type(m) is not str:
            raise JsonRpcErr(400, -32600, "method must be a string")
        if not m:
            raise JsonRpcErr(400, -32600, "method must not be empty")
        if has_result or has_error:
            raise JsonRpcErr(400, -32600, "JSON-RPC request must not include result or error")
        params_val = item.get("params")
        params_is_obj = type(params_val) is dict
        params_is_arr = type(params_val) is list
        if m == "initialize":
            if in_batch:
                raise JsonRpcErr(400, -32600, "initialize is forbidden inside a batch")
            if not has_id:
                raise JsonRpcErr(400, -32600, "initialize must include an id")
            if not has_params or not params_is_obj:
                raise JsonRpcErr(400, -32602, "initialize requires an object params")
            pv = params_val.get("protocolVersion")
            if pv is None:
                raise JsonRpcErr(400, -32602, "initialize missing params.protocolVersion")
            if type(pv) is not str or not pv:
                raise JsonRpcErr(400, -32602, "initialize params.protocolVersion must be a string")
            return {
                "is_notification": False,
                "is_client_response": False,
                "id": id_val,
                "method": m,
                "params": params_val,
                "init_protocol_version": pv,
            }
        if has_params and not (params_is_obj or params_is_arr):
            raise JsonRpcErr(400, -32600, "JSON-RPC params must be an object or array")
        return {
            "is_notification": not has_id,
            "is_client_response": False,
            "id": id_val,
            "method": m,
            "params": params_val,
            "init_protocol_version": None,
        }

    # Client response
    if has_params:
        raise JsonRpcErr(400, -32600, "JSON-RPC response must not include params")
    if not has_id:
        raise JsonRpcErr(400, -32600, "missing method in JSON-RPC request")
    if has_result == has_error:
        raise JsonRpcErr(400, -32600, "JSON-RPC message must have method or exactly one of result/error")
    return {
        "is_notification": False,
        "is_client_response": True,
        "id": id_val,
        "method": "",
        "params": None,
        "init_protocol_version": None,
    }


def _check_no_fractional_ids_raw(raw_text: str, doc: Any) -> None:
    """Ensure integer IDs written as 1.0 are also rejected like in Blood Cursor."""
    # Look for "id": <number> with '.' inside; Python json.loads converts 1.0 to float already,
    # so type(val) is float handles 1.5 and 1.0!
    return


def parse_jsonrpc_payload(raw_text: str, max_bytes: int, allow_batch: bool) -> tuple[bool, list[dict[str, Any]]]:
    raw_bytes = raw_text.encode("utf-8")
    if len(raw_bytes) > max_bytes:
        raise JsonRpcErr(413, -32600, f"payload size {len(raw_bytes)} exceeds limit {max_bytes}")
    try:
        doc = parse_strict_json_str(raw_text, max_bytes=max_bytes)
    except ProtocolErr as exc:
        raise JsonRpcErr(413, -32600, exc.detail) from exc
    except ValueError as exc:
        raise JsonRpcErr(400, -32700, str(exc)) from exc

    if type(doc) is dict:
        return False, [_validate_jsonrpc_item(doc, in_batch=False)]
    if type(doc) is list:
        if not allow_batch:
            raise JsonRpcErr(400, -32600, "JSON-RPC batching is not permitted for this session/protocol version")
        if not doc:
            raise JsonRpcErr(400, -32600, "JSON-RPC batch array must not be empty")
        return True, [_validate_jsonrpc_item(el, in_batch=True) for el in doc]
    raise JsonRpcErr(400, -32600, "JSON-RPC payload must be an object or array")


def format_sse_event(ev: dict[str, str]) -> str:
    if "\n" in ev["id"] or "\r" in ev["id"]:
        raise ProtocolErr(400, "invalid_sse_id", "SSE event id must not contain CR or LF")
    if "\n" in ev["event"] or "\r" in ev["event"]:
        raise ProtocolErr(400, "invalid_sse_event", "SSE event name must not contain CR or LF")
    parts: list[str] = []
    if ev["id"]:
        parts.append(f"id: {ev['id']}\n")
    if ev["event"]:
        parts.append(f"event: {ev['event']}\n")
    lines = ev["data"].split("\n")
    for line in lines:
        if line.endswith("\r"):
            line = line[:-1]
        parts.append(f"data: {line}\n")
    parts.append("\n")
    return "".join(parts)


def format_sse_stream(events: list[dict[str, str]]) -> str:
    return "".join(format_sse_event(ev) for ev in events)


def _task_wire(rec: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "taskId": rec["task_id"],
        "status": rec["status"],
    }
    if rec["status_message"] is not None:
        out["statusMessage"] = rec["status_message"]
    out["pollInterval"] = rec["poll_interval_ms"]
    out["createdAt"] = rec["created_at_ms"]
    out["lastUpdatedAt"] = rec["last_updated_at_ms"]
    if rec["input_prompt"] is not None:
        out["inputPrompt"] = rec["input_prompt"]
    if rec["input_schema_obj"] is not None:
        out["inputSchema"] = rec["input_schema_obj"]
    if rec["result_obj"] is not None:
        out["result"] = rec["result_obj"]
    if rec["error_obj"] is not None:
        out["error"] = rec["error_obj"]
    return out


def _transition_task(rec: dict[str, Any], next_status: str, detail: str | None, now_ms: int) -> None:
    cur = rec["status"]
    if next_status not in TASK_STATUSES or next_status not in VALID_TASK_TRANSITIONS.get(cur, frozenset()):
        raise ProtocolErr(400, "task_transition_error", f"illegal task transition {cur} -> {next_status}")
    rec["status"] = next_status
    rec["last_updated_at_ms"] = now_ms
    if detail is not None:
        rec["status_message"] = detail


def _subscription_matches(sub: dict[str, Any], method: str, resource_uri: str | None) -> bool:
    if method == "notifications/tools/list_changed":
        return bool(sub["tools_list_changed"])
    if method == "notifications/prompts/list_changed":
        return bool(sub["prompts_list_changed"])
    if method == "notifications/resources/list_changed":
        return bool(sub["resources_list_changed"])
    if method == "notifications/resources/updated":
        return resource_uri is not None and resource_uri in sub["resource_uris"]
    if method in ("notifications/tasks", "notifications/tasks/status"):
        return bool(sub["include_tasks"])
    return False


class McpHttpEngine:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config) if config is not None else default_engine_config()
        self.tools: list[dict[str, Any]] = [
            {
                "name": "echo_validated",
                "description": "Echo validated message, count, mode, and optional tags",
                "input_schema_json": '{"type":"object","required":["message","count","mode"],"additionalProperties":false,"properties":{"message":{"type":"string","minLength":1,"maxLength":256},"count":{"type":"integer","minimum":1,"maximum":100},"mode":{"type":"string","enum":["fast","safe"]},"tags":{"type":"array","items":{"type":"string","minLength":1}}}}',
                "input_schema_obj": {
                    "type": "object",
                    "required": ["message", "count", "mode"],
                    "additionalProperties": False,
                    "properties": {
                        "message": {"type": "string", "minLength": 1, "maxLength": 256},
                        "count": {"type": "integer", "minimum": 1, "maximum": 100},
                        "mode": {"type": "string", "enum": ["fast", "safe"]},
                        "tags": {"type": "array", "items": {"type": "string", "minLength": 1}},
                    },
                },
                "task_support": "forbidden",
            },
            {
                "name": "approval_task",
                "description": "Deterministic task requiring human approval input",
                "input_schema_json": '{"type":"object","required":["action"],"additionalProperties":false,"properties":{"action":{"type":"string","minLength":1},"auto_advance":{"type":"boolean"}}}',
                "input_schema_obj": {
                    "type": "object",
                    "required": ["action"],
                    "additionalProperties": False,
                    "properties": {
                        "action": {"type": "string", "minLength": 1},
                        "auto_advance": {"type": "boolean"},
                    },
                },
                "task_support": "required",
            },
        ]
        self.sessions: dict[str, dict[str, Any]] = {}
        self.active_session_count = 0
        self.next_req_id = 1
        self.next_session_num = 1
        self.next_task_num = 1
        self.next_sub_num = 1

    def _finish_json(
        self,
        status: int,
        session_id: str | None,
        proto_version: str | None,
        body: str,
        extra_headers: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "headers": extra_headers or [],
            "content_type": "application/json",
            "body": body,
            "sse_events": [],
            "session_id": session_id,
            "protocol_version": proto_version,
        }

    def _finish_sse(
        self,
        status: int,
        session_id: str | None,
        proto_version: str | None,
        events: list[dict[str, str]],
        extra_headers: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        headers = list(extra_headers or [])
        if not any(h["name"].lower() == "cache-control" for h in headers):
            headers.append({"name": "Cache-Control", "value": "no-cache"})
        return {
            "status": status,
            "headers": headers,
            "content_type": "text/event-stream",
            "body": format_sse_stream(events),
            "sse_events": list(events),
            "session_id": session_id,
            "protocol_version": proto_version,
        }

    def _finish_empty(
        self,
        status: int,
        session_id: str | None,
        proto_version: str | None,
        extra_headers: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "headers": extra_headers or [],
            "content_type": "",
            "body": "",
            "sse_events": [],
            "session_id": session_id,
            "protocol_version": proto_version,
        }

    def _record_sse(self, rec: dict[str, Any], seq: int, event_name: str, data: str) -> dict[str, str]:
        ev = {"id": f"{rec['session_id']}-{seq}", "event": event_name, "data": data}
        buf = rec["sse_events"]
        seqs = rec["sse_seqs"]
        if len(buf) >= MAX_SSE_HISTORY:
            buf.pop(0)
            seqs.pop(0)
        buf.append(ev)
        seqs.append(seq)
        return ev

    def _emit_notification_in_session(
        self,
        rec: dict[str, Any],
        method: str,
        params_obj: Any,
        resource_uri: str | None,
    ) -> int:
        if not any(_subscription_matches(s, method, resource_uri) for s in rec["subscriptions"]):
            return 0
        payload = compact_json({"jsonrpc": "2.0", "method": method, "params": params_obj})
        seq = rec["next_seq"]
        rec["next_seq"] += 1
        self._record_sse(rec, seq, "message", payload)
        return 1

    def emit_notification(
        self,
        session_id: str,
        method: str,
        params_json: str,
        resource_uri: str | None,
    ) -> int:
        params_obj = parse_strict_json_str(params_json)
        rec = self.sessions.get(session_id)
        if rec is None:
            raise ProtocolErr(404, "session_error", f"unknown session '{session_id}'")
        if rec["terminated"]:
            raise ProtocolErr(404, "session_error", f"session '{session_id}' is terminated")
        return self._emit_notification_in_session(rec, method, params_obj, resource_uri)

    def advance_task(
        self,
        session_id: str,
        task_id: str,
        next_status: str,
        detail: str | None,
    ) -> dict[str, Any]:
        rec = self.sessions.get(session_id)
        if rec is None:
            raise ProtocolErr(404, "session_error", f"unknown session '{session_id}'")
        if rec["terminated"]:
            raise ProtocolErr(404, "session_error", f"session '{session_id}' is terminated")
        for t in rec["tasks"]:
            if t["task_id"] == task_id:
                _transition_task(t, next_status, detail, t["last_updated_at_ms"])
                wire = _task_wire(t)
                self._emit_notification_in_session(rec, "notifications/tasks", wire, None)
                return self._task_record_external(t)
        raise ProtocolErr(404, "session_error", f"task '{task_id}' not found in session '{session_id}'")

    def _task_record_external(self, t: dict[str, Any]) -> dict[str, Any]:
        return {
            "task_id": t["task_id"],
            "session_id": t["session_id"],
            "status": t["status"],
            "status_message": t["status_message"],
            "poll_interval_ms": t["poll_interval_ms"],
            "created_at_ms": t["created_at_ms"],
            "last_updated_at_ms": t["last_updated_at_ms"],
            "input_prompt": t["input_prompt"],
            "input_schema_json": compact_json(t["input_schema_obj"]) if t["input_schema_obj"] is not None else None,
            "result_json": compact_json(t["result_obj"]) if t["result_obj"] is not None else None,
            "error_json": compact_json(t["error_obj"]) if t["error_obj"] is not None else None,
        }

    def _check_rate_limit(self, rec: dict[str, Any], now_ms: int, units: int) -> int | None:
        max_reqs = self.config["rate_limit_max"]
        win_ms = self.config["rate_limit_window_ms"]
        if max_reqs == 0:
            return win_ms if win_ms > 0 else 1000
        ts = rec["rate_timestamps_ms"]
        if win_ms > 0:
            cutoff = max(0, now_ms - win_ms)
            rec["rate_timestamps_ms"] = [t for t in ts if t > cutoff]
            ts = rec["rate_timestamps_ms"]
        if len(ts) + units > max_reqs:
            if win_ms == 0:
                return 1000
            if not ts:
                return win_ms
            expires_at = ts[0] + win_ms
            return max(1, expires_at - now_ms) if expires_at > now_ms else 1
        for _ in range(units):
            ts.append(now_ms)
        return None

    def _retry_headers(self, retry_ms: int) -> list[dict[str, str]]:
        secs = (retry_ms + 999) // 1000
        return [{"name": "Retry-After", "value": str(max(1, secs))}]

    def _rpc_err(self, id_val: Any, code: int, msg: str) -> str:
        return compact_json({"jsonrpc": "2.0", "id": id_val, "error": {"code": code, "message": msg}})

    def _rpc_res(self, id_val: Any, result_obj: Any) -> str:
        return compact_json({"jsonrpc": "2.0", "id": id_val, "result": result_obj})

    def _http_err(self, code: str, detail: str) -> str:
        return compact_json({"error": code, "detail": detail})

    def _build_initialize_result(self, ver: str) -> dict[str, Any]:
        caps: dict[str, Any] = {
            "tools": {"listChanged": True},
            "prompts": {"listChanged": True},
            "resources": {"subscribe": True, "listChanged": True},
        }
        if is_at_least_2025_11_25(ver):
            caps["tasks"] = {"list": {}, "cancel": {}, "requests": {"tools": {"call": {}}}}
        if ver == PROTO_2026_07_28:
            caps["extensions"] = {
                "io.modelcontextprotocol/tasks": {},
                "io.modelcontextprotocol/subscriptions": {},
            }
        return {
            "protocolVersion": ver,
            "capabilities": caps,
            "serverInfo": {"name": "blood-mcp-http", "version": "0.2.0"},
        }

    def _dispatch_rpc_item(
        self, rec: dict[str, Any], item: dict[str, Any], now_ms: int
    ) -> tuple[str | None, list[dict[str, str]] | None]:
        if item["is_notification"] or item["is_client_response"]:
            return None, None
        id_val = item["id"]
        method = item["method"]
        params = item["params"]

        if method == "ping":
            return self._rpc_res(id_val, {}), None
        if method == "prompts/list":
            return self._rpc_res(id_val, {"prompts": []}), None
        if method == "resources/list":
            return self._rpc_res(id_val, {"resources": []}), None
        if method == "tools/list":
            tools_out = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "inputSchema": t["input_schema_obj"],
                    "execution": {"taskSupport": t["task_support"]},
                }
                for t in self.tools
            ]
            return self._rpc_res(id_val, {"tools": tools_out}), None

        if method == "tools/call":
            if type(params) is not dict:
                return self._rpc_err(id_val, -32602, "tools/call params must be an object"), None
            if "name" not in params:
                return self._rpc_err(id_val, -32602, "tools/call missing params.name"), None
            tname = params["name"]
            if type(tname) is not str:
                return self._rpc_err(id_val, -32602, "tools/call params.name must be a string"), None
            args_obj = params.get("arguments", {})
            if type(args_obj) is not dict:
                return self._rpc_err(id_val, -32602, "tools/call params.arguments must be an object"), None
            has_task = False
            if "task" in params:
                if type(params["task"]) is not dict:
                    return self._rpc_err(id_val, -32602, "tools/call params.task must be an object"), None
                has_task = True
            meta = params.get("_meta")
            if type(meta) is dict and "io.modelcontextprotocol/tasks" in meta:
                has_task = True

            tool = next((t for t in self.tools if t["name"] == tname), None)
            if tool is None:
                return self._rpc_err(id_val, -32602, f"unknown tool '{tname}'"), None
            if tool["task_support"] == "forbidden" and has_task:
                return self._rpc_err(id_val, -32602, f"tool '{tname}' forbids task execution"), None
            if tool["task_support"] == "required" and not has_task:
                return self._rpc_err(id_val, -32602, f"tool '{tname}' requires task execution"), None
            try:
                validate_schema_obj(tool["input_schema_obj"], args_obj, "", 0)
            except SchemaErr as exc:
                return self._rpc_err(id_val, -32602, f"schema violation at {exc.path}: {exc.detail}"), None

            args_raw = compact_json(args_obj)
            auto_advance = args_obj.get("auto_advance", True)
            if type(auto_advance) is not bool:
                auto_advance = True

            if has_task:
                if len(rec["tasks"]) >= MAX_TASKS_PER_SESSION:
                    return self._rpc_err(id_val, -32002, "task capacity per session exceeded"), None
                tid = f"task-{rec['session_id']}-{self.next_task_num}"
                self.next_task_num += 1
                task_rec: dict[str, Any] = {
                    "task_id": tid,
                    "session_id": rec["session_id"],
                    "status": "submitted",
                    "status_message": "Task submitted",
                    "poll_interval_ms": 250,
                    "created_at_ms": now_ms,
                    "last_updated_at_ms": now_ms,
                    "input_prompt": None,
                    "input_schema_obj": None,
                    "result_obj": None,
                    "error_obj": None,
                }
                if tool["name"] == "approval_task" and auto_advance:
                    _transition_task(task_rec, "working", "Preparing approval prompt", now_ms)
                    _transition_task(task_rec, "input_required", "Approval input required", now_ms)
                    task_rec["input_prompt"] = "Approval required for task"
                    task_rec["input_schema_obj"] = {
                        "type": "object",
                        "required": ["approved", "reason"],
                        "additionalProperties": False,
                        "properties": {
                            "approved": {"type": "boolean"},
                            "reason": {"type": "string", "minLength": 3},
                        },
                    }
                elif tool["name"] != "approval_task":
                    _transition_task(task_rec, "working", "Executing tool", now_ms)
                    _transition_task(task_rec, "completed", "Tool completed", now_ms)
                    task_rec["result_obj"] = {
                        "content": [{"type": "text", "text": args_raw}],
                        "structuredContent": args_obj,
                        "isError": False,
                    }
                rec["tasks"].append(task_rec)
                wire = _task_wire(task_rec)
                self._emit_notification_in_session(rec, "notifications/tasks", wire, None)
                return self._rpc_res(id_val, {"task": wire}), None

            return self._rpc_res(
                id_val,
                {
                    "content": [{"type": "text", "text": args_raw}],
                    "structuredContent": args_obj,
                    "isError": False,
                },
            ), None

        if method == "tasks/get":
            if type(params) is not dict or "taskId" not in params:
                return self._rpc_err(id_val, -32602, "missing required param 'taskId'"), None
            tid = params["taskId"]
            if type(tid) is not str or not tid:
                return self._rpc_err(id_val, -32602, "taskId must be a string"), None
            t = next((x for x in rec["tasks"] if x["task_id"] == tid and x["session_id"] == rec["session_id"]), None)
            if t is None:
                return self._rpc_err(id_val, -32602, f"task '{tid}' not found in active session"), None
            return self._rpc_res(id_val, _task_wire(t)), None

        if method == "tasks/list":
            return self._rpc_res(id_val, {"tasks": [_task_wire(t) for t in rec["tasks"]]}), None

        if method == "tasks/cancel":
            if type(params) is not dict or "taskId" not in params:
                return self._rpc_err(id_val, -32602, "missing required param 'taskId'"), None
            tid = params["taskId"]
            if type(tid) is not str or not tid:
                return self._rpc_err(id_val, -32602, "taskId must be a string"), None
            t = next((x for x in rec["tasks"] if x["task_id"] == tid and x["session_id"] == rec["session_id"]), None)
            if t is None:
                return self._rpc_err(id_val, -32602, f"task '{tid}' not found in active session"), None
            try:
                _transition_task(t, "cancelled", "Cancelled by client", now_ms)
            except ProtocolErr as exc:
                return self._rpc_err(id_val, -32602, exc.detail), None
            wire = _task_wire(t)
            self._emit_notification_in_session(rec, "notifications/tasks", wire, None)
            return self._rpc_res(id_val, wire), None

        if method == "tasks/update":
            if type(params) is not dict:
                return self._rpc_err(id_val, -32602, "tasks/update params must be an object"), None
            if "taskId" not in params or type(params["taskId"]) is not str:
                return self._rpc_err(id_val, -32602, "tasks/update missing params.taskId"), None
            if "input" not in params:
                return self._rpc_err(id_val, -32602, "tasks/update missing params.input"), None
            tid = params["taskId"]
            inp = params["input"]
            complete = params.get("complete", True)
            if type(complete) is not bool:
                return self._rpc_err(id_val, -32602, "complete must be a boolean"), None
            t = next((x for x in rec["tasks"] if x["task_id"] == tid and x["session_id"] == rec["session_id"]), None)
            if t is None:
                return self._rpc_err(id_val, -32602, f"task '{tid}' not found in active session"), None
            if t["status"] != "input_required":
                return self._rpc_err(
                    id_val,
                    -32602,
                    f"task '{tid}' is in status '{t['status']}', expected input_required",
                ), None
            if t["input_schema_obj"] is not None:
                try:
                    validate_schema_obj(t["input_schema_obj"], inp, "", 0)
                except SchemaErr as exc:
                    return self._rpc_err(id_val, -32602, f"schema violation at {exc.path}: {exc.detail}"), None
            _transition_task(t, "working", "Processing submitted input", now_ms)
            if complete:
                _transition_task(t, "completed", "Completed", now_ms)
                inp_raw = compact_json(inp)
                t["result_obj"] = {
                    "content": [{"type": "text", "text": inp_raw}],
                    "structuredContent": inp,
                    "isError": False,
                }
            wire = _task_wire(t)
            self._emit_notification_in_session(rec, "notifications/tasks", wire, None)
            return self._rpc_res(id_val, wire), None

        if method == "tasks/result":
            if rec["version"] == PROTO_2026_07_28:
                return self._rpc_err(
                    id_val,
                    -32601,
                    "tasks/result is not supported in protocol version 2026-07-28",
                ), None
            if type(params) is not dict or "taskId" not in params:
                return self._rpc_err(id_val, -32602, "missing required param 'taskId'"), None
            tid = params["taskId"]
            if type(tid) is not str or not tid:
                return self._rpc_err(id_val, -32602, "taskId must be a string"), None
            t = next((x for x in rec["tasks"] if x["task_id"] == tid and x["session_id"] == rec["session_id"]), None)
            if t is None:
                return self._rpc_err(id_val, -32602, f"task '{tid}' not found in active session"), None
            if t["status"] == "completed":
                return self._rpc_res(id_val, t["result_obj"] if t["result_obj"] is not None else {}), None
            return self._rpc_err(id_val, -32602, f"task '{tid}' is in status '{t['status']}'"), None

        if method == "subscriptions/listen":
            if len(rec["subscriptions"]) >= MAX_SUBSCRIPTIONS_PER_SESSION:
                return self._rpc_err(id_val, -32002, "subscription limit per session exceeded"), None
            sub_id = f"sub-{rec['session_id']}-{self.next_sub_num}"
            self.next_sub_num += 1
            if params is None:
                sub = {
                    "subscription_id": sub_id,
                    "session_id": rec["session_id"],
                    "tools_list_changed": False,
                    "prompts_list_changed": False,
                    "resources_list_changed": False,
                    "resource_uris": [],
                    "include_tasks": False,
                }
            else:
                if type(params) is not dict:
                    return self._rpc_err(
                        id_val,
                        -32602,
                        "schema violation at /params: subscriptions/listen params must be an object",
                    ), None
                for k in params.keys():
                    if k not in LISTEN_FIELDS:
                        return self._rpc_err(
                            id_val,
                            -32602,
                            f"schema violation at /params/{k}: unknown subscriptions/listen field '{k}'",
                        ), None
                for bf, path in (
                    ("toolsListChanged", "/params/toolsListChanged"),
                    ("promptsListChanged", "/params/promptsListChanged"),
                    ("resourcesListChanged", "/params/resourcesListChanged"),
                    ("includeTasks", "/params/includeTasks"),
                ):
                    if bf in params and type(params[bf]) is not bool:
                        return self._rpc_err(
                            id_val, -32602, f"schema violation at {path}: {bf} must be boolean"
                        ), None
                res_uris: list[str] = []
                if "resourceSubscriptions" in params:
                    rs = params["resourceSubscriptions"]
                    if type(rs) is not list or any(type(u) is not str for u in rs):
                        return self._rpc_err(
                            id_val,
                            -32602,
                            "schema violation at /params/resourceSubscriptions: must be array of strings",
                        ), None
                    res_uris = list(rs)
                sub = {
                    "subscription_id": sub_id,
                    "session_id": rec["session_id"],
                    "tools_list_changed": params.get("toolsListChanged", False),
                    "prompts_list_changed": params.get("promptsListChanged", False),
                    "resources_list_changed": params.get("resourcesListChanged", False),
                    "resource_uris": res_uris,
                    "include_tasks": params.get("includeTasks", False),
                }
            rec["subscriptions"].append(sub)
            resp_json = self._rpc_res(id_val, {"_meta": {"io.modelcontextprotocol/subscriptionId": sub_id}})
            ack_json = compact_json(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/subscriptions/acknowledged",
                    "params": {
                        "subscriptionId": sub_id,
                        "_meta": {"io.modelcontextprotocol/subscriptionId": sub_id},
                    },
                }
            )
            seq1 = rec["next_seq"]
            rec["next_seq"] += 1
            ev1 = self._record_sse(rec, seq1, "message", resp_json)
            seq2 = rec["next_seq"]
            rec["next_seq"] += 1
            ev2 = self._record_sse(rec, seq2, "message", ack_json)
            return None, [ev1, ev2]

        if method == "subscriptions/unsubscribe":
            if type(params) is not dict or "subscriptionId" not in params:
                return self._rpc_err(id_val, -32602, "missing required param 'subscriptionId'"), None
            sub_id = params["subscriptionId"]
            if type(sub_id) is not str or not sub_id:
                return self._rpc_err(id_val, -32602, "subscriptionId must be a string"), None
            idx = next((i for i, s in enumerate(rec["subscriptions"]) if s["subscription_id"] == sub_id), None)
            if idx is None:
                return self._rpc_err(id_val, -32602, f"subscription '{sub_id}' not found in active session"), None
            rec["subscriptions"].pop(idx)
            return self._rpc_res(id_val, {"unsubscribed": True}), None

        return self._rpc_err(id_val, -32601, f"method '{method}' not found"), None

    def handle_http(self, req: dict[str, Any]) -> dict[str, Any]:
        self.next_req_id += 1
        now_ms = req["now_ms"]

        try:
            validate_http_security(req, self.config)
        except ProtocolErr as exc:
            hdrs: list[dict[str, str]] = []
            if exc.status == 405:
                allow_val = "GET, POST, DELETE" if self.config["allow_delete_session"] else "GET, POST"
                hdrs.append({"name": "Allow", "value": allow_val})
            return self._finish_json(exc.status, None, None, self._http_err(exc.code, exc.detail), hdrs)

        try:
            sess_hdr = _get_single_header_ci(req["headers"], "mcp-session-id", 400)
        except ProtocolErr as exc:
            return self._finish_json(exc.status, None, None, self._http_err("bad_session_header", exc.detail))

        if req["method"] == "GET":
            if sess_hdr is None:
                return self._finish_json(400, None, None, self._http_err("missing_session_id", "Mcp-Session-Id header is required"))
            rec = self.sessions.get(sess_hdr)
            if rec is None or rec["terminated"]:
                return self._finish_json(404, None, None, self._http_err("session_error", f"unknown or terminated session '{sess_hdr}'"))
            ver_str = rec["version"]
            try:
                _validate_protocol_version_header(req["headers"], ver_str)
            except ProtocolErr as exc:
                return self._finish_json(exc.status, sess_hdr, ver_str, self._http_err("protocol_version_error", exc.detail))
            try:
                last_ev_id = _get_single_header_ci(req["headers"], "last-event-id", 400)
            except ProtocolErr as exc:
                return self._finish_json(exc.status, sess_hdr, ver_str, self._http_err("invalid_last_event_id", exc.detail))

            rl_retry = self._check_rate_limit(rec, now_ms, 1)
            if rl_retry is not None:
                return self._finish_json(
                    429,
                    sess_hdr,
                    ver_str,
                    self._http_err("rate_limit_exceeded", "rate limit exceeded"),
                    self._retry_headers(rl_retry),
                )
            if last_ev_id is not None:
                if not last_ev_id:
                    return self._finish_json(400, sess_hdr, ver_str, self._http_err("invalid_last_event_id", "Last-Event-ID must not be empty"))
                prefix = f"{sess_hdr}-"
                if last_ev_id.startswith(prefix):
                    rest = last_ev_id[len(prefix) :]
                    if not _DIGITS_RE.match(rest):
                        return self._finish_json(400, sess_hdr, ver_str, self._http_err("invalid_last_event_id", "invalid Last-Event-ID sequence number"))
                    last_seq = int(rest)
                elif "-" in last_ev_id:
                    return self._finish_json(400, sess_hdr, ver_str, self._http_err("invalid_last_event_id", "Last-Event-ID does not match active session"))
                else:
                    if not _DIGITS_RE.match(last_ev_id):
                        return self._finish_json(400, sess_hdr, ver_str, self._http_err("invalid_last_event_id", "invalid Last-Event-ID format"))
                    last_seq = int(last_ev_id)
                replay_events = [ev for ev, seq in zip(rec["sse_events"], rec["sse_seqs"]) if seq > last_seq]
            else:
                replay_events = list(rec["sse_events"])
            return self._finish_sse(200, sess_hdr, ver_str, replay_events)

        if req["method"] == "DELETE":
            if sess_hdr is None:
                return self._finish_json(400, None, None, self._http_err("missing_session_id", "Mcp-Session-Id header is required"))
            rec = self.sessions.get(sess_hdr)
            if rec is None or rec["terminated"]:
                return self._finish_json(404, None, None, self._http_err("session_error", f"unknown or terminated session '{sess_hdr}'"))
            ver_str = rec["version"]
            try:
                _validate_protocol_version_header(req["headers"], ver_str)
            except ProtocolErr as exc:
                return self._finish_json(exc.status, sess_hdr, ver_str, self._http_err("protocol_version_error", exc.detail))
            rec["terminated"] = True
            rec["rate_timestamps_ms"] = []
            rec["sse_events"] = []
            rec["sse_seqs"] = []
            rec["tasks"] = []
            rec["subscriptions"] = []
            if self.active_session_count > 0:
                self.active_session_count -= 1
            return self._finish_empty(204, sess_hdr, ver_str)

        # POST /mcp
        session_allows_batch = False
        if sess_hdr is not None:
            srec = self.sessions.get(sess_hdr)
            if srec is not None and not srec["terminated"] and not is_at_least_2025_06_18(srec["version"]):
                session_allows_batch = True

        try:
            is_batch, items = parse_jsonrpc_payload(req["body"], self.config["max_payload_bytes"], session_allows_batch)
        except JsonRpcErr as exc:
            return self._finish_json(exc.status, None, None, self._rpc_err(None, exc.code, exc.detail))

        if not is_batch and items[0]["method"] == "initialize":
            if sess_hdr is not None:
                return self._finish_json(
                    400,
                    None,
                    None,
                    self._rpc_err(items[0]["id"], -32600, "initialize must not carry Mcp-Session-Id"),
                )
            if self.active_session_count >= MAX_SESSIONS:
                return self._finish_json(
                    429,
                    None,
                    None,
                    self._http_err("max_sessions_reached", f"active session capacity ({MAX_SESSIONS}) exhausted"),
                    self._retry_headers(1000),
                )
            req_ver = items[0]["init_protocol_version"] or PROTO_2025_11_25
            negotiated = negotiate_proto_version(req_ver)
            new_sid = f"mcp-sess-{self.next_session_num}"
            self.next_session_num += 1
            self.sessions[new_sid] = {
                "session_id": new_sid,
                "version": negotiated,
                "next_seq": 1,
                "terminated": False,
                "rate_timestamps_ms": [now_ms],
                "sse_events": [],
                "sse_seqs": [],
                "tasks": [],
                "subscriptions": [],
            }
            self.active_session_count += 1
            init_res = self._build_initialize_result(negotiated)
            return self._finish_json(200, new_sid, negotiated, self._rpc_res(items[0]["id"], init_res))

        if sess_hdr is None:
            return self._finish_json(400, None, None, self._http_err("missing_session_id", "Mcp-Session-Id header is required"))
        rec = self.sessions.get(sess_hdr)
        if rec is None or rec["terminated"]:
            return self._finish_json(404, None, None, self._http_err("session_error", f"unknown or terminated session '{sess_hdr}'"))
        ver_str = rec["version"]
        try:
            _validate_protocol_version_header(req["headers"], ver_str)
        except ProtocolErr as exc:
            return self._finish_json(exc.status, sess_hdr, ver_str, self._http_err("protocol_version_error", exc.detail))

        rl_retry = self._check_rate_limit(rec, now_ms, len(items))
        if rl_retry is not None:
            return self._finish_json(
                429,
                sess_hdr,
                ver_str,
                self._http_err("rate_limit_exceeded", "rate limit exceeded"),
                self._retry_headers(rl_retry),
            )

        if not is_batch:
            resp_json, sse_events = self._dispatch_rpc_item(rec, items[0], now_ms)
            if sse_events is not None:
                return self._finish_sse(200, sess_hdr, ver_str, sse_events)
            if resp_json is not None:
                return self._finish_json(200, sess_hdr, ver_str, resp_json)
            return self._finish_empty(202, sess_hdr, ver_str)

        responses: list[str] = []
        for item in items:
            resp_json, sse_events = self._dispatch_rpc_item(rec, item, now_ms)
            if resp_json is not None:
                responses.append(resp_json)
            elif sse_events:
                responses.append(sse_events[0]["data"])
        if not responses:
            return self._finish_empty(202, sess_hdr, ver_str)
        return self._finish_json(200, sess_hdr, ver_str, "[" + ",".join(responses) + "]")


def _normalize_http_req(obj: Any) -> dict[str, Any]:
    if type(obj) is not dict:
        raise CliInputErr("HttpRequest must be a JSON object")
    extra = set(obj.keys()) - HTTP_REQ_FIELDS
    if extra:
        raise CliInputErr(f"unknown HttpRequest field: {sorted(extra)[0]}")
    for req_k in ("method", "path", "headers", "body"):
        if req_k not in obj:
            raise CliInputErr(f"missing HttpRequest field: {req_k}")
    if type(obj["method"]) is not str or type(obj["path"]) is not str or type(obj["body"]) is not str:
        raise CliInputErr("HttpRequest method/path/body must be strings")
    if type(obj["headers"]) is not list:
        raise CliInputErr("HttpRequest headers must be an array")
    hdrs: list[dict[str, str]] = []
    for h in obj["headers"]:
        if type(h) is not dict or set(h.keys()) != HTTP_HDR_FIELDS:
            raise CliInputErr("HttpHeader must have exactly name and value")
        if type(h["name"]) is not str or type(h["value"]) is not str:
            raise CliInputErr("HttpHeader name and value must be strings")
        hdrs.append({"name": h["name"], "value": h["value"]})
    now_ms = obj.get("now_ms", 0)
    if type(now_ms) is not int or now_ms < 0:
        raise CliInputErr("now_ms must be u64")
    loopback = obj.get("remote_is_loopback", True)
    if type(loopback) is not bool:
        raise CliInputErr("remote_is_loopback must be bool")
    return {
        "method": obj["method"],
        "path": obj["path"],
        "headers": hdrs,
        "body": obj["body"],
        "now_ms": now_ms,
        "remote_is_loopback": loopback,
    }


def _normalize_engine_config(obj: Any) -> dict[str, Any]:
    if type(obj) is not dict:
        raise CliInputErr("EngineConfig must be a JSON object")
    extra = set(obj.keys()) - ENGINE_CFG_FIELDS
    if extra:
        raise CliInputErr(f"unknown EngineConfig field: {sorted(extra)[0]}")
    cfg = default_engine_config()
    if "allowed_origins" in obj:
        if type(obj["allowed_origins"]) is not list or any(type(x) is not str for x in obj["allowed_origins"]):
            raise CliInputErr("allowed_origins must be list of strings")
        cfg["allowed_origins"] = list(obj["allowed_origins"])
    if "allowed_hosts" in obj:
        if type(obj["allowed_hosts"]) is not list or any(type(x) is not str for x in obj["allowed_hosts"]):
            raise CliInputErr("allowed_hosts must be list of strings")
        cfg["allowed_hosts"] = list(obj["allowed_hosts"])
    if "allow_delete_session" in obj:
        if type(obj["allow_delete_session"]) is not bool:
            raise CliInputErr("allow_delete_session must be bool")
        cfg["allow_delete_session"] = obj["allow_delete_session"]
    for ukey in ("max_payload_bytes", "rate_limit_max", "rate_limit_window_ms"):
        if ukey in obj:
            if type(obj[ukey]) is not int or obj[ukey] < 0:
                raise CliInputErr(f"{ukey} must be u64")
            cfg[ukey] = obj[ukey]
    return cfg


def _response_has_error(resp: dict[str, Any]) -> bool:
    if resp["status"] >= 400:
        return True
    if resp["content_type"] == "application/json" and resp["body"]:
        try:
            doc = json.loads(resp["body"])
        except ValueError:
            return True
        if isinstance(doc, dict) and "error" in doc:
            return True
        if isinstance(doc, list) and any(isinstance(el, dict) and "error" in el for el in doc):
            return True
    return False


def run_self_conformance(now_ms: int = 1000) -> dict[str, Any]:
    eng = McpHttpEngine()
    checks: list[dict[str, Any]] = []

    def hdrs(
        host: str,
        origin: str | None = None,
        accept: str | None = None,
        ct: str | None = None,
        sid: str | None = None,
        ver: str | None = None,
    ) -> list[dict[str, str]]:
        out = [{"name": "Host", "value": host}]
        if origin is not None:
            out.append({"name": "Origin", "value": origin})
        if accept is not None:
            out.append({"name": "Accept", "value": accept})
        if ct is not None:
            out.append({"name": "Content-Type", "value": ct})
        if sid is not None:
            out.append({"name": "Mcp-Session-Id", "value": sid})
        if ver is not None:
            out.append({"name": "MCP-Protocol-Version", "value": ver})
        return out

    accept_post = "application/json, text/event-stream"

    r_404 = eng.handle_http({"method": "GET", "path": "/wrong", "headers": hdrs("127.0.0.1:8765", accept="text/event-stream"), "body": "", "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "path_404", "passed": r_404["status"] == 404, "detail": f"status={r_404['status']}"})

    r_405 = eng.handle_http({"method": "PUT", "path": "/mcp", "headers": hdrs("127.0.0.1:8765"), "body": "", "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "method_405_allow", "passed": r_405["status"] == 405 and bool(r_405["headers"]), "detail": f"status={r_405['status']}"})

    r_origin = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", origin="https://evil.example", accept=accept_post, ct="application/json"), "body": '{"jsonrpc":"2.0","id":1,"method":"ping"}', "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "origin_403", "passed": r_origin["status"] == 403, "detail": f"status={r_origin['status']}"})

    r_host = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("evil.example:8765", accept=accept_post, ct="application/json"), "body": '{"jsonrpc":"2.0","id":1,"method":"ping"}', "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "host_403", "passed": r_host["status"] == 403, "detail": f"status={r_host['status']}"})

    r_406 = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept="application/json", ct="application/json"), "body": '{"jsonrpc":"2.0","id":1,"method":"ping"}', "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "accept_406", "passed": r_406["status"] == 406, "detail": f"status={r_406['status']}"})

    r_init = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", origin="http://127.0.0.1:8765", accept=accept_post, ct="application/json"), "body": '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28"}}', "now_ms": now_ms, "remote_is_loopback": True})
    sid = r_init["session_id"] or ""
    checks.append({"name": "initialize_2026_07_28", "passed": r_init["status"] == 200 and len(sid) > 0, "detail": f"status={r_init['status']}, sid={sid}"})

    r_batch_26 = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept=accept_post, ct="application/json", sid=sid, ver=PROTO_2026_07_28), "body": '[{"jsonrpc":"2.0","id":2,"method":"ping"}]', "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "reject_batch_2026_07_28", "passed": r_batch_26["status"] == 400, "detail": f"status={r_batch_26['status']}"})

    r_notif = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept=accept_post, ct="application/json", sid=sid, ver=PROTO_2026_07_28), "body": '{"jsonrpc":"2.0","method":"notifications/initialized"}', "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "notification_202", "passed": r_notif["status"] == 202, "detail": f"status={r_notif['status']}"})

    r_sub = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept=accept_post, ct="application/json", sid=sid, ver=PROTO_2026_07_28), "body": '{"jsonrpc":"2.0","id":3,"method":"subscriptions/listen","params":{"toolsListChanged":true,"includeTasks":true}}', "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "subscriptions_listen_sse", "passed": r_sub["status"] == 200 and r_sub["content_type"] == "text/event-stream" and len(r_sub["sse_events"]) == 2, "detail": f"status={r_sub['status']}, events={len(r_sub['sse_events'])}"})

    q1 = eng.emit_notification(sid, "notifications/tools/list_changed", "{}", None)
    q2 = eng.emit_notification(sid, "notifications/prompts/list_changed", "{}", None)
    checks.append({"name": "filtered_notifications", "passed": q1 == 1 and q2 == 0, "detail": f"filtered={q1 == 1 and q2 == 0}"})

    r_tc = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept=accept_post, ct="application/json", sid=sid, ver=PROTO_2026_07_28), "body": '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"approval_task","arguments":{"action":"deploy"},"task":{"ttl":5000}}}', "now_ms": now_ms, "remote_is_loopback": True})
    task_id = f"task-{sid}-1"
    checks.append({"name": "task_approval_input_required", "passed": r_tc["status"] == 200 and '"input_required"' in r_tc["body"], "detail": f"status={r_tc['status']}"})

    r_tu = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept=accept_post, ct="application/json", sid=sid, ver=PROTO_2026_07_28), "body": compact_json({"jsonrpc": "2.0", "id": 5, "method": "tasks/update", "params": {"taskId": task_id, "input": {"approved": True, "reason": "looks good"}}}), "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "task_update_completed", "passed": r_tu["status"] == 200 and '"completed"' in r_tu["body"], "detail": f"status={r_tu['status']}"})

    r_ti = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept=accept_post, ct="application/json", sid=sid, ver=PROTO_2026_07_28), "body": compact_json({"jsonrpc": "2.0", "id": 6, "method": "tasks/cancel", "params": {"taskId": task_id}}), "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "task_illegal_terminal_transition", "passed": r_ti["status"] == 200 and "-32602" in r_ti["body"], "detail": f"body={r_ti['body']}"})

    r_del = eng.handle_http({"method": "DELETE", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", sid=sid, ver=PROTO_2026_07_28), "body": "", "now_ms": now_ms, "remote_is_loopback": True})
    r_reuse = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept=accept_post, ct="application/json", sid=sid, ver=PROTO_2026_07_28), "body": '{"jsonrpc":"2.0","id":7,"method":"ping"}', "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "delete_and_reuse_404", "passed": r_del["status"] == 204 and r_reuse["status"] == 404, "detail": f"del={r_del['status']}, reuse={r_reuse['status']}"})

    r_init_03 = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept=accept_post, ct="application/json"), "body": '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}', "now_ms": now_ms, "remote_is_loopback": True})
    sid_03 = r_init_03["session_id"] or ""
    r_b03 = eng.handle_http({"method": "POST", "path": "/mcp", "headers": hdrs("127.0.0.1:8765", accept=accept_post, ct="application/json", sid=sid_03), "body": '[{"jsonrpc":"2.0","id":2,"method":"ping"},{"jsonrpc":"2.0","method":"notifications/initialized"}]', "now_ms": now_ms, "remote_is_loopback": True})
    checks.append({"name": "batch_2025_03_26_allowed", "passed": r_b03["status"] == 200 and r_b03["body"].startswith("["), "detail": f"status={r_b03['status']}"})

    failed = sum(1 for c in checks if not c["passed"])
    return {"passed": failed == 0, "total": len(checks), "failed": failed, "checks": checks}


def _write_line(obj: Any) -> None:
    sys.stdout.write(compact_json(obj) + "\n")
    sys.stdout.flush()


def run_session() -> int:
    eng = McpHttpEngine()
    while True:
        raw_line = sys.stdin.buffer.readline(MAX_PAYLOAD_BYTES + 2)
        if not raw_line:
            break
        if len(raw_line) > MAX_PAYLOAD_BYTES and not raw_line.endswith(b"\n"):
            while True:
                chunk = sys.stdin.buffer.readline(65536)
                if not chunk or chunk.endswith(b"\n"):
                    break
            _write_line({"ok": False, "exit_code": 2, "error": f"session line exceeds {MAX_PAYLOAD_BYTES} byte limit"})
            continue
        stripped = raw_line.rstrip(b"\r\n")
        if len(stripped) > MAX_PAYLOAD_BYTES:
            _write_line({"ok": False, "exit_code": 2, "error": f"session line exceeds {MAX_PAYLOAD_BYTES} byte limit"})
            continue
        if not stripped.strip():
            continue
        try:
            cmd = parse_strict_json_str(stripped.decode("utf-8"))
            if type(cmd) is not dict:
                raise CliInputErr("SessionCommand must be a JSON object")
            extra = set(cmd.keys()) - SESSION_CMD_FIELDS
            if extra:
                raise CliInputErr(f"unknown SessionCommand field: {sorted(extra)[0]}")
            op = cmd.get("op")
            if type(op) is not str:
                raise CliInputErr("missing required field: op")
            if op == "http":
                req = _normalize_http_req(cmd.get("req"))
                resp = eng.handle_http(req)
                _write_line({"ok": True, "exit_code": 0, "response": resp})
            elif op == "validate_schema":
                sj = cmd.get("schema_json")
                ij = cmd.get("instance_json")
                if type(sj) is not str or type(ij) is not str:
                    raise CliInputErr("validate_schema requires schema_json and instance_json strings")
                try:
                    validate_schema_str(sj, ij)
                    _write_line({"ok": True, "exit_code": 0, "valid": True, "detail": "ok"})
                except SchemaErr as exc:
                    _write_line({"ok": False, "exit_code": 1, "valid": False, "path": exc.path, "detail": exc.detail})
            elif op == "validate_jsonrpc":
                pv = cmd.get("protocol_version")
                pj = cmd.get("payload_json")
                if type(pv) is not str or type(pj) is not str:
                    raise CliInputErr("validate_jsonrpc requires protocol_version and payload_json strings")
                allow_batch = pv == PROTO_2025_03_26
                try:
                    is_batch, items = parse_jsonrpc_payload(pj, MAX_PAYLOAD_BYTES, allow_batch)
                    if is_batch:
                        kind = "batch"
                    elif items[0]["is_notification"]:
                        kind = "notification"
                    elif items[0]["is_client_response"]:
                        kind = "response"
                    else:
                        kind = "request"
                    _write_line({"ok": True, "exit_code": 0, "valid": True, "kind": kind})
                except JsonRpcErr as exc:
                    _write_line({"ok": False, "exit_code": 1, "valid": False, "code": exc.code, "detail": exc.detail})
            elif op == "notify":
                sid = cmd.get("session_id")
                method = cmd.get("method")
                pjson = cmd.get("params_json")
                ruri = cmd.get("resource_uri")
                if type(sid) is not str or type(method) is not str or type(pjson) is not str:
                    raise CliInputErr("notify requires session_id, method, params_json strings")
                if ruri is not None and type(ruri) is not str:
                    raise CliInputErr("resource_uri must be string or null")
                try:
                    queued = eng.emit_notification(sid, method, pjson, ruri)
                    _write_line({"ok": True, "exit_code": 0, "queued": queued})
                except ProtocolErr as exc:
                    _write_line({"ok": False, "exit_code": 1, "error": exc.detail})
            elif op == "advance_task":
                sid = cmd.get("session_id")
                tid = cmd.get("task_id")
                st = cmd.get("status")
                det = cmd.get("detail")
                if type(sid) is not str or type(tid) is not str or type(st) is not str:
                    raise CliInputErr("advance_task requires session_id, task_id, status strings")
                if det is not None and type(det) is not str:
                    raise CliInputErr("detail must be string or null")
                try:
                    task = eng.advance_task(sid, tid, st, det)
                    _write_line({"ok": True, "exit_code": 0, "task": task})
                except ProtocolErr as exc:
                    _write_line({"ok": False, "exit_code": 1, "error": exc.detail})
            elif op == "reset":
                eng = McpHttpEngine()
                _write_line({"ok": True, "exit_code": 0, "reset": True})
            elif op == "conformance":
                summary = run_self_conformance(1000)
                code = 0 if summary["passed"] else 1
                _write_line({"ok": summary["passed"], "exit_code": code, "summary": summary})
            else:
                _write_line({"ok": False, "exit_code": 2, "error": f"unknown op: {op}"})
        except (CliInputErr, ProtocolErr, ValueError, UnicodeDecodeError) as exc:
            _write_line({"ok": False, "exit_code": 2, "error": str(exc)})
    return 0


def run_oneshot(subcmd: str) -> int:
    raw = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
    if len(raw) > MAX_PAYLOAD_BYTES:
        _write_line({"ok": False, "exit_code": 2, "error": f"input exceeds {MAX_PAYLOAD_BYTES} byte limit"})
        return 2
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        _write_line({"ok": False, "exit_code": 2, "error": f"invalid UTF-8: {exc}"})
        return 2

    if subcmd == "conformance":
        if text.strip():
            try:
                obj = parse_strict_json_str(text)
                if type(obj) is not dict or obj:
                    raise CliInputErr("conformance input must be empty or {}")
            except (CliInputErr, ProtocolErr, ValueError) as exc:
                _write_line({"ok": False, "exit_code": 2, "error": str(exc)})
                return 2
        summary = run_self_conformance(1000)
        _write_line(summary)
        return 0 if summary["passed"] else 1

    if subcmd == "validate":
        try:
            obj = parse_strict_json_str(text)
            if type(obj) is not dict or "kind" not in obj:
                raise CliInputErr("validate input must be object with kind")
            kind = obj["kind"]
            if kind == "http":
                req = _normalize_http_req(obj.get("req"))
                try:
                    validate_http_security(req, default_engine_config())
                    _write_line({"ok": True, "exit_code": 0, "status": 200, "detail": "ok"})
                    return 0
                except ProtocolErr as exc:
                    _write_line({"ok": False, "exit_code": 1, "status": exc.status, "detail": exc.detail})
                    return 1
            elif kind == "jsonrpc":
                pv = obj.get("protocol_version")
                pj = obj.get("payload_json")
                if type(pv) is not str or type(pj) is not str:
                    raise CliInputErr("jsonrpc validate requires protocol_version and payload_json")
                try:
                    is_batch, items = parse_jsonrpc_payload(pj, MAX_PAYLOAD_BYTES, pv == PROTO_2025_03_26)
                    _write_line({"ok": True, "exit_code": 0, "status": 200, "detail": "batch" if is_batch else items[0]["method"] or "ok"})
                    return 0
                except JsonRpcErr as exc:
                    _write_line({"ok": False, "exit_code": 1, "status": exc.status, "detail": exc.detail})
                    return 1
            elif kind == "schema":
                sj = obj.get("schema_json")
                ij = obj.get("instance_json")
                if type(sj) is not str or type(ij) is not str:
                    raise CliInputErr("schema validate requires schema_json and instance_json")
                try:
                    validate_schema_str(sj, ij)
                    _write_line({"ok": True, "exit_code": 0, "status": 200, "detail": "ok"})
                    return 0
                except SchemaErr as exc:
                    _write_line({"ok": False, "exit_code": 1, "status": 400, "detail": f"{exc.path}: {exc.detail}"})
                    return 1
            else:
                raise CliInputErr(f"unknown validate kind: {kind}")
        except (CliInputErr, ProtocolErr, ValueError) as exc:
            _write_line({"ok": False, "exit_code": 2, "error": str(exc)})
            return 2

    if subcmd == "dispatch":
        try:
            obj = parse_strict_json_str(text)
            if type(obj) is not dict:
                raise CliInputErr("dispatch input must be a JSON object")
            if "requests" in obj:
                extra = set(obj.keys()) - DISPATCH_ENVELOPE_FIELDS
                if extra:
                    raise CliInputErr(f"unknown dispatch envelope field: {sorted(extra)[0]}")
                cfg = _normalize_engine_config(obj["config"]) if obj.get("config") is not None else default_engine_config()
                if type(obj["requests"]) is not list:
                    raise CliInputErr("requests must be a JSON array")
                reqs = [_normalize_http_req(r) for r in obj["requests"]]
                eng = McpHttpEngine(cfg)
                resps = [eng.handle_http(r) for r in reqs]
                any_err = any(_response_has_error(r) for r in resps)
                code = 1 if any_err else 0
                _write_line({"ok": code == 0, "exit_code": code, "responses": resps})
                return code
            req = _normalize_http_req(obj)
            eng = McpHttpEngine()
            resp = eng.handle_http(req)
            code = 1 if _response_has_error(resp) else 0
            _write_line(resp)
            return code
        except (CliInputErr, ProtocolErr, ValueError) as exc:
            _write_line({"ok": False, "exit_code": 2, "error": str(exc)})
            return 2

    _write_line({"ok": False, "exit_code": 2, "error": f"unknown subcommand: {subcmd}"})
    return 2


class PythonHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr: tuple[str, int], family: socket.AddressFamily) -> None:
        self.address_family = family
        self.engine = McpHttpEngine()
        self.engine_lock = threading.Lock()
        super().__init__(addr, PythonMcpHandler)


class PythonMcpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: PythonHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json_bytes(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.wfile.flush()

    def _handle_any(self) -> None:
        if self.command == "GET" and self.path == "/healthz":
            self._send_json_bytes(200, b'{"ok":true,"respawns":0}')
            return

        if self.headers.get("Transfer-Encoding") is not None:
            self.close_connection = True
            self._send_json_bytes(400, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Transfer-Encoding unsupported"}}')
            return

        cl_values = self.headers.get_all("Content-Length") or []
        if len(cl_values) > 1:
            self.close_connection = True
            self._send_json_bytes(400, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Duplicate Content-Length"}}')
            return

        if not cl_values:
            if self.command == "POST":
                self.close_connection = True
                self._send_json_bytes(400, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Missing Content-Length"}}')
                return
            body_text = ""
        else:
            raw_cl = cl_values[0].strip()
            if not _DIGITS_RE.match(raw_cl):
                self.close_connection = True
                self._send_json_bytes(400, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid Content-Length"}}')
                return
            cl_val = int(raw_cl)
            if cl_val > MAX_PAYLOAD_BYTES:
                self.close_connection = True
                self._send_json_bytes(413, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Payload exceeds 1 MiB limit"}}')
                return
            raw_body = self.rfile.read(min(cl_val, MAX_PAYLOAD_BYTES + 1)) if cl_val > 0 else b""
            if len(raw_body) != cl_val:
                self.close_connection = True
                self._send_json_bytes(400, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Body shorter than Content-Length"}}')
                return
            try:
                body_text = raw_body.decode("utf-8")
            except UnicodeDecodeError:
                self.close_connection = True
                self._send_json_bytes(400, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"Invalid UTF-8"}}')
                return

        headers_list = [{"name": k, "value": v} for k, v in self.headers.items()]
        remote_is_loopback = False
        try:
            remote_is_loopback = ipaddress.ip_address(self.client_address[0]).is_loopback
        except (IndexError, ValueError):
            pass

        req = {
            "method": self.command,
            "path": self.path,
            "headers": headers_list,
            "body": body_text,
            "now_ms": int(time.monotonic() * 1000),
            "remote_is_loopback": remote_is_loopback,
        }
        with self.server.engine_lock:
            resp = self.server.engine.handle_http(req)

        status = int(resp["status"])
        content_type = resp["content_type"]
        session_id = resp["session_id"]
        proto_version = resp["protocol_version"]
        body_bytes = resp["body"].encode("utf-8") if resp["body"] else b""

        self.send_response(status)
        seen: set[str] = set()
        for hdr in resp["headers"]:
            name = hdr["name"].strip()
            if name and name.lower() not in ("content-length", "transfer-encoding"):
                self.send_header(name, hdr["value"])
                seen.add(name.lower())
        if content_type and "content-type" not in seen:
            self.send_header("Content-Type", content_type)
        if session_id and "mcp-session-id" not in seen:
            self.send_header("Mcp-Session-Id", session_id)
        if proto_version and "mcp-protocol-version" not in seen:
            self.send_header("MCP-Protocol-Version", proto_version)
        if content_type == "text/event-stream" and "cache-control" not in seen:
            self.send_header("Cache-Control", "no-cache")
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


def run_http(host: str, port: int) -> int:
    cand = host.strip()
    if cand.startswith("[") and cand.endswith("]"):
        cand = cand[1:-1]
    if cand not in ("127.0.0.1", "::1"):
        sys.stderr.write("Error: host must be loopback 127.0.0.1 or ::1\n")
        return 2
    ip = ipaddress.ip_address(cand)
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    server = PythonHttpServer((str(ip), port), family)

    def _stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    prev_int = signal.signal(signal.SIGINT, _stop)
    prev_term = signal.signal(signal.SIGTERM, _stop)
    b_host, b_port = server.server_address[0], server.server_address[1]
    fmt_host = f"[{b_host}]" if ":" in b_host else b_host
    sys.stdout.write(f"listening on http://{fmt_host}:{b_port}/mcp\n")
    sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Python stdlib MCP Streamable HTTP baseline.")
    parser.add_argument("mode", nargs="?", choices=["--session", "dispatch", "validate", "conformance", "--http"])
    parser.add_argument("--session", action="store_true", help="Run persistent NDJSON session loop.")
    parser.add_argument("--http", action="store_true", help="Run loopback HTTP server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)

    if args.session or args.mode == "--session":
        return run_session()
    if args.http or args.mode == "--http":
        return run_http(args.host, args.port)
    if args.mode in ("dispatch", "validate", "conformance"):
        return run_oneshot(args.mode)
    _write_line({"ok": False, "exit_code": 2, "error": "expected mode: --session | dispatch | validate | conformance | --http"})
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
