#!/usr/bin/env python3
"""Offline MCP Streamable HTTP protocol verifier & demo. Python 3.10+ stdlib only (python3 -I safe)."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from typing import Any

VERSION = "0.2.0"
SCHEMA_VERSION = "blood-mcp-http/v1"
MAX_PAYLOAD_BYTES = 1_048_576
DEFAULT_RATE_LIMIT_MAX = 60
DEFAULT_RATE_LIMIT_WINDOW_MS = 10_000
MAX_SSE_HISTORY = 256
MAX_SESSIONS = 1024
MAX_TASKS_PER_SESSION = 256
MAX_SUBSCRIPTIONS_PER_SESSION = 64
MAX_SCHEMA_DEPTH = 128
MAX_JSON_DEPTH = 128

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

TASK_STATUSES = frozenset({"submitted", "working", "input_required", "completed", "failed", "cancelled"})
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


class InputFormatErr(Exception):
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


def _check_json_depth(value: Any, max_depth: int = MAX_JSON_DEPTH) -> None:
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
        raise ValueError(f"JSON nesting depth exceeds {MAX_JSON_DEPTH}") from exc
    _check_json_depth(parsed, MAX_JSON_DEPTH)
    return parsed


def compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def negotiate_proto_version(requested: str) -> str:
    return requested if requested in SUPPORTED_VERSIONS else PROTO_2025_11_25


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
        return set(a.keys()) == set(b.keys()) and all(_json_values_equal(a[k], b[k]) for k in a)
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
            if not any(type(el) is str and _matches_single_type(instance, el, path) for el in t):
                raise SchemaErr("value does not match any allowed schema type", path)
        else:
            raise SchemaErr("schema type must be a string or array of strings", path)

    if "const" in schema:
        if not _json_values_equal(instance, schema["const"]):
            raise SchemaErr("value does not match const", path)

    if "enum" in schema:
        enum_vals = schema["enum"]
        if type(enum_vals) is not list:
            raise SchemaErr("schema enum must be an array", path)
        if not any(_json_values_equal(instance, item) for item in enum_vals):
            raise SchemaErr("value is not in enum", path)

    if type(instance) is str:
        slen = len(instance)
        if "minLength" in schema:
            ml = schema["minLength"]
            if type(ml) is not int or ml < 0 or slen < ml:
                raise SchemaErr(f"string length {slen} violates minLength {ml}", path)
        if "maxLength" in schema:
            xl = schema["maxLength"]
            if type(xl) is not int or xl < 0 or slen > xl:
                raise SchemaErr(f"string length {slen} violates maxLength {xl}", path)

    if (type(instance) is int or type(instance) is float) and type(instance) is not bool:
        if "minimum" in schema and instance < schema["minimum"]:
            raise SchemaErr("number is less than minimum", path)
        if "maximum" in schema and instance > schema["maximum"]:
            raise SchemaErr("number exceeds maximum", path)
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            raise SchemaErr("number must be greater than exclusiveMinimum", path)
        if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
            raise SchemaErr("number must be less than exclusiveMaximum", path)

    if type(instance) is list:
        if "minItems" in schema and len(instance) < schema["minItems"]:
            raise SchemaErr(f"array length {len(instance)} is less than minItems {schema['minItems']}", path)
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            raise SchemaErr(f"array length {len(instance)} exceeds maxItems {schema['maxItems']}", path)
        if "items" in schema:
            for idx, elem in enumerate(instance):
                validate_schema_obj(schema["items"], elem, f"{path}/{idx}", depth + 1)
        if schema.get("uniqueItems") is True:
            for i in range(len(instance)):
                for j in range(i + 1, len(instance)):
                    if _json_values_equal(instance[i], instance[j]):
                        raise SchemaErr("array items must be unique", f"{path}/{j}")

    if type(instance) is dict:
        if "minProperties" in schema and len(instance) < schema["minProperties"]:
            raise SchemaErr(f"object property count {len(instance)} is less than minProperties {schema['minProperties']}", path)
        if "maxProperties" in schema and len(instance) > schema["maxProperties"]:
            raise SchemaErr(f"object property count {len(instance)} exceeds maxProperties {schema['maxProperties']}", path)
        props = schema.get("properties")
        add_props = schema.get("additionalProperties")
        for k, v in instance.items():
            child_path = f"{path}/{k}"
            if type(props) is dict and k in props:
                validate_schema_obj(props[k], v, child_path, depth + 1)
            elif add_props is not None:
                if type(add_props) is bool:
                    if not add_props:
                        raise SchemaErr(f"additional property '{k}' is not allowed", child_path)
                elif type(add_props) is dict:
                    validate_schema_obj(add_props, v, child_path, depth + 1)
        if "required" in schema:
            for req_name in schema["required"]:
                if req_name not in instance:
                    raise SchemaErr(f"missing required property '{req_name}'", f"{path}/{req_name}")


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
    return val if 1 <= val <= 65535 else None


def _has_forbidden_authority_chars(s: str) -> bool:
    if not s:
        return True
    return any(ord(ch) <= 32 or ord(ch) == 127 or ch in "@/\\?#" for ch in s)


def _parse_authority_host_port(auth: str) -> tuple[str, int | None] | None:
    if _has_forbidden_authority_chars(auth):
        return None
    if auth.startswith("["):
        end_idx = auth.find("]")
        if end_idx <= 1 or "[" in auth[1:end_idx]:
            return None
        host_lower = auth[: end_idx + 1].lower()
        rest = auth[end_idx + 1 :]
        if not rest:
            return host_lower, None
        if not rest.startswith(":"):
            return None
        p = _parse_port_strict(rest[1:])
        return (host_lower, p) if p is not None else None
    if "]" in auth or auth.count(":") > 1:
        return None
    if ":" in auth:
        ci = auth.index(":")
        if ci == 0:
            return None
        p = _parse_port_strict(auth[ci + 1 :])
        return (auth[:ci].lower(), p) if p is not None else None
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
    allowed = [e.lower() for e in config["allowed_hosts"]]
    if host_lower not in allowed and full_host not in allowed:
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
    if scheme_lower not in ("http", "https") or "://" in after:
        raise ProtocolErr(403, "invalid_origin", "invalid Origin scheme or authority")
    parsed = _parse_authority_host_port(after)
    if parsed is None:
        raise ProtocolErr(403, "invalid_origin", "Origin authority contains forbidden characters or invalid port")
    host_lower, port_opt = parsed
    base_origin = f"{scheme_lower}://{host_lower}"
    full_origin = f"{base_origin}:{port_opt}" if port_opt is not None else base_origin
    allowed = [e.lower() for e in config["allowed_origins"]]
    if base_origin not in allowed and full_origin not in allowed:
        raise ProtocolErr(403, "forbidden_origin", f"Origin '{origin_val}' is not allowed")


def _validate_content_length_and_size(headers: list[dict[str, str]], body_len: int, max_bytes: int) -> None:
    raw_cl = _get_single_header_ci(headers, "content-length", 400)
    if raw_cl is not None:
        trimmed = raw_cl.strip()
        if not trimmed or not _DIGITS_RE.match(trimmed):
            raise ProtocolErr(400, "invalid_content_length", "Content-Length must be a non-negative integer")
        cl_val = int(trimmed)
        if cl_val > max_bytes or body_len > max_bytes:
            raise ProtocolErr(413, "payload_too_large", f"payload size {max(cl_val, body_len)} exceeds limit {max_bytes}")
        if cl_val != body_len:
            raise ProtocolErr(400, "content_length_mismatch", f"Content-Length {cl_val} != body {body_len}")
    elif body_len > max_bytes:
        raise ProtocolErr(413, "payload_too_large", f"payload size {body_len} exceeds limit {max_bytes}")


def _validate_content_type_post(headers: list[dict[str, str]]) -> None:
    ct = _get_single_header_ci(headers, "content-type", 415)
    if ct is None:
        raise ProtocolErr(415, "unsupported_media_type", "Content-Type: application/json is required")
    parts = ct.split(";")
    if not parts or parts[0].strip().lower() != "application/json":
        raise ProtocolErr(415, "unsupported_media_type", "Content-Type must be application/json")
    for param in parts[1:]:
        p = param.strip()
        if not p:
            continue
        if "=" not in p:
            raise ProtocolErr(415, "unsupported_media_type", "invalid Content-Type parameter")
        pname, pval = p.split("=", 1)
        if pname.strip().lower() == "charset":
            pv = pval.strip().strip('"')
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
                if "=" in param:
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

    if method == "POST" and not (has_json and has_sse):
        raise ProtocolErr(406, "not_acceptable", "POST /mcp requires Accept application/json and text/event-stream")
    if method == "GET" and not has_sse:
        raise ProtocolErr(406, "not_acceptable", "GET /mcp requires Accept text/event-stream")


def validate_http_security(req: dict[str, Any], config: dict[str, Any]) -> None:
    if req["path"] != "/mcp":
        raise ProtocolErr(404, "not_found", f"unknown endpoint path '{req['path']}'")
    method = req["method"]
    if method not in ("POST", "GET", "DELETE") or (method == "DELETE" and not config["allow_delete_session"]):
        raise ProtocolErr(405, "method_not_allowed", f"method '{method}' is not allowed on /mcp")
    if not req.get("remote_is_loopback", True):
        raise ProtocolErr(403, "forbidden_remote", "non-loopback remote address is forbidden")
    _validate_host_header(req["headers"], config)
    _validate_origin_header(req["headers"], config)
    if method == "POST":
        _validate_content_length_and_size(req["headers"], len(req["body"].encode("utf-8")), config["max_payload_bytes"])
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
            raise ProtocolErr(400, "protocol_version_mismatch", f"MCP-Protocol-Version '{v_str}' mismatch")
    elif is_at_least_2025_06_18(session_ver):
        raise ProtocolErr(400, "missing_protocol_version", "MCP-Protocol-Version header required for >= 2025-06-18")


def _validate_id_val(val: Any) -> Any:
    if type(val) in (str, int):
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
    if item.get("jsonrpc") != "2.0":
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
        if type(m) is not str or not m:
            raise JsonRpcErr(400, -32600, "method must be a non-empty string")
        if has_result or has_error:
            raise JsonRpcErr(400, -32600, "JSON-RPC request must not include result or error")
        pv = item.get("params")
        if m == "initialize":
            if in_batch:
                raise JsonRpcErr(400, -32600, "initialize is forbidden inside a batch")
            if not has_id:
                raise JsonRpcErr(400, -32600, "initialize must include an id")
            if not has_params or type(pv) is not dict:
                raise JsonRpcErr(400, -32602, "initialize requires an object params")
            prot = pv.get("protocolVersion")
            if type(prot) is not str or not prot:
                raise JsonRpcErr(400, -32602, "initialize params.protocolVersion must be a non-empty string")
            return {"is_notification": False, "is_client_response": False, "id": id_val, "method": m, "params": pv, "init_protocol_version": prot}
        if has_params and type(pv) not in (dict, list):
            raise JsonRpcErr(400, -32600, "JSON-RPC params must be an object or array")
        return {"is_notification": not has_id, "is_client_response": False, "id": id_val, "method": m, "params": pv, "init_protocol_version": None}

    if has_params or not has_id or (has_result == has_error):
        raise JsonRpcErr(400, -32600, "invalid JSON-RPC response message")
    return {"is_notification": False, "is_client_response": True, "id": id_val, "method": "", "params": None, "init_protocol_version": None}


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


def format_sse_stream(events: list[dict[str, str]]) -> str:
    parts: list[str] = []
    for ev in events:
        if "\n" in ev["id"] or "\r" in ev["id"] or "\n" in ev["event"] or "\r" in ev["event"]:
            raise ProtocolErr(400, "invalid_sse", "SSE id/event must not contain CR/LF")
        if ev["id"]:
            parts.append(f"id: {ev['id']}\n")
        if ev["event"]:
            parts.append(f"event: {ev['event']}\n")
        for line in ev["data"].split("\n"):
            parts.append(f"data: {line.rstrip(chr(13))}\n")
        parts.append("\n")
    return "".join(parts)


def _task_wire(rec: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"taskId": rec["task_id"], "status": rec["status"]}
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


class McpHttpVerifierEngine:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config) if config is not None else default_engine_config()
        self.tools = [
            {
                "name": "echo_validated",
                "description": "Echo validated message, count, mode, and optional tags",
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
        self.next_session_num = 1
        self.next_task_num = 1
        self.next_sub_num = 1

    def _finish(self, status: int, ct: str, body: str, sid: str | None = None, ver: str | None = None, headers: list[dict[str, str]] | None = None, sse: list[dict[str, str]] | None = None) -> dict[str, Any]:
        return {
            "status": status,
            "headers": headers or [],
            "content_type": ct,
            "body": body,
            "sse_events": sse or [],
            "session_id": sid,
            "protocol_version": ver,
        }

    def _record_sse(self, rec: dict[str, Any], seq: int, event_name: str, data: str) -> dict[str, str]:
        ev = {"id": f"{rec['session_id']}-{seq}", "event": event_name, "data": data}
        if len(rec["sse_events"]) >= MAX_SSE_HISTORY:
            rec["sse_events"].pop(0)
            rec["sse_seqs"].pop(0)
        rec["sse_events"].append(ev)
        rec["sse_seqs"].append(seq)
        return ev

    def _rpc_err(self, id_val: Any, code: int, msg: str) -> str:
        return compact_json({"jsonrpc": "2.0", "id": id_val, "error": {"code": code, "message": msg}})

    def _rpc_res(self, id_val: Any, result_obj: Any) -> str:
        return compact_json({"jsonrpc": "2.0", "id": id_val, "result": result_obj})

    def _dispatch_rpc_item(self, rec: dict[str, Any], item: dict[str, Any], now_ms: int) -> tuple[str | None, list[dict[str, str]] | None]:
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
            return self._rpc_res(
                id_val,
                {
                    "tools": [
                        {
                            "name": t["name"],
                            "description": t["description"],
                            "inputSchema": t["input_schema_obj"],
                            "execution": {"taskSupport": t["task_support"]},
                        }
                        for t in self.tools
                    ]
                },
            ), None

        if method == "tools/call":
            if type(params) is not dict or type(params.get("name")) is not str:
                return self._rpc_err(id_val, -32602, "tools/call requires params.name"), None
            args_obj = params.get("arguments", {})
            if type(args_obj) is not dict:
                return self._rpc_err(id_val, -32602, "tools/call params.arguments must be an object"), None
            has_task = "task" in params or (type(params.get("_meta")) is dict and "io.modelcontextprotocol/tasks" in params["_meta"])
            tool = next((t for t in self.tools if t["name"] == params["name"]), None)
            if tool is None:
                return self._rpc_err(id_val, -32602, f"unknown tool '{params['name']}'"), None
            if tool["task_support"] == "forbidden" and has_task:
                return self._rpc_err(id_val, -32602, f"tool '{tool['name']}' forbids task execution"), None
            if tool["task_support"] == "required" and not has_task:
                return self._rpc_err(id_val, -32602, f"tool '{tool['name']}' requires task execution"), None
            try:
                validate_schema_obj(tool["input_schema_obj"], args_obj)
            except SchemaErr as exc:
                return self._rpc_err(id_val, -32602, f"schema violation at {exc.path}: {exc.detail}"), None

            if has_task:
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
                if tool["name"] == "approval_task" and args_obj.get("auto_advance", True) is not False:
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
                rec["tasks"].append(task_rec)
                wire = _task_wire(task_rec)
                return self._rpc_res(id_val, {"task": wire}), None

            return self._rpc_res(
                id_val,
                {"content": [{"type": "text", "text": compact_json(args_obj)}], "structuredContent": args_obj, "isError": False},
            ), None

        if method == "tasks/get":
            tid = params.get("taskId") if type(params) is dict else None
            t = next((x for x in rec["tasks"] if x["task_id"] == tid and x["session_id"] == rec["session_id"]), None)
            if t is None:
                return self._rpc_err(id_val, -32602, f"task '{tid}' not found in active session"), None
            return self._rpc_res(id_val, _task_wire(t)), None

        if method == "tasks/list":
            return self._rpc_res(id_val, {"tasks": [_task_wire(t) for t in rec["tasks"]]}), None

        if method == "tasks/cancel":
            tid = params.get("taskId") if type(params) is dict else None
            t = next((x for x in rec["tasks"] if x["task_id"] == tid and x["session_id"] == rec["session_id"]), None)
            if t is None:
                return self._rpc_err(id_val, -32602, f"task '{tid}' not found in active session"), None
            try:
                _transition_task(t, "cancelled", "Cancelled by client", now_ms)
            except ProtocolErr as exc:
                return self._rpc_err(id_val, -32602, exc.detail), None
            return self._rpc_res(id_val, _task_wire(t)), None

        if method == "tasks/update":
            if type(params) is not dict or type(params.get("taskId")) is not str or "input" not in params:
                return self._rpc_err(id_val, -32602, "tasks/update requires taskId and input"), None
            tid = params["taskId"]
            t = next((x for x in rec["tasks"] if x["task_id"] == tid and x["session_id"] == rec["session_id"]), None)
            if t is None:
                return self._rpc_err(id_val, -32602, f"task '{tid}' not found in active session"), None
            if t["status"] != "input_required":
                return self._rpc_err(id_val, -32602, f"task '{tid}' is '{t['status']}', expected input_required"), None
            if t["input_schema_obj"] is not None:
                try:
                    validate_schema_obj(t["input_schema_obj"], params["input"])
                except SchemaErr as exc:
                    return self._rpc_err(id_val, -32602, f"schema violation at {exc.path}: {exc.detail}"), None
            _transition_task(t, "working", "Processing submitted input", now_ms)
            if params.get("complete", True):
                _transition_task(t, "completed", "Completed", now_ms)
                t["result_obj"] = {"content": [{"type": "text", "text": compact_json(params["input"])}], "structuredContent": params["input"], "isError": False}
            return self._rpc_res(id_val, _task_wire(t)), None

        if method == "tasks/result":
            if rec["version"] == PROTO_2026_07_28:
                return self._rpc_err(id_val, -32601, "tasks/result is not supported in protocol version 2026-07-28"), None
            tid = params.get("taskId") if type(params) is dict else None
            t = next((x for x in rec["tasks"] if x["task_id"] == tid and x["session_id"] == rec["session_id"]), None)
            if t is None:
                return self._rpc_err(id_val, -32602, f"task '{tid}' not found in active session"), None
            if t["status"] == "completed":
                return self._rpc_res(id_val, t["result_obj"] or {}), None
            return self._rpc_err(id_val, -32602, f"task '{tid}' is in status '{t['status']}'"), None

        if method == "subscriptions/listen":
            sub_id = f"sub-{rec['session_id']}-{self.next_sub_num}"
            self.next_sub_num += 1
            if params is not None and type(params) is not dict:
                return self._rpc_err(id_val, -32602, "subscriptions/listen params must be object"), None
            if type(params) is dict:
                for k in params.keys():
                    if k not in LISTEN_FIELDS:
                        return self._rpc_err(id_val, -32602, f"unknown subscriptions/listen field '{k}'"), None
            rec["subscriptions"].append({"subscription_id": sub_id, "params": params or {}})
            resp_json = self._rpc_res(id_val, {"_meta": {"io.modelcontextprotocol/subscriptionId": sub_id}})
            ack_json = compact_json({"jsonrpc": "2.0", "method": "notifications/subscriptions/acknowledged", "params": {"subscriptionId": sub_id, "_meta": {"io.modelcontextprotocol/subscriptionId": sub_id}}})
            ev1 = self._record_sse(rec, rec["next_seq"], "message", resp_json)
            rec["next_seq"] += 1
            ev2 = self._record_sse(rec, rec["next_seq"], "message", ack_json)
            rec["next_seq"] += 1
            return None, [ev1, ev2]

        return self._rpc_err(id_val, -32601, f"method '{method}' not found"), None

    def handle_http(self, req: dict[str, Any]) -> dict[str, Any]:
        now_ms = int(req.get("now_ms", 0))
        try:
            validate_http_security(req, self.config)
        except ProtocolErr as exc:
            hdrs = [{"name": "Allow", "value": "GET, POST, DELETE"}] if exc.status == 405 else []
            return self._finish(exc.status, "application/json", compact_json({"error": exc.code, "detail": exc.detail}), headers=hdrs)

        try:
            sess_hdr = _get_single_header_ci(req["headers"], "mcp-session-id", 400)
        except ProtocolErr as exc:
            return self._finish(exc.status, "application/json", compact_json({"error": "bad_session_header", "detail": exc.detail}))

        if req["method"] == "GET":
            if sess_hdr is None:
                return self._finish(400, "application/json", compact_json({"error": "missing_session_id", "detail": "Mcp-Session-Id required"}))
            rec = self.sessions.get(sess_hdr)
            if rec is None or rec["terminated"]:
                return self._finish(404, "application/json", compact_json({"error": "session_error", "detail": "unknown or terminated session"}))
            ver_str = rec["version"]
            try:
                _validate_protocol_version_header(req["headers"], ver_str)
                last_ev_id = _get_single_header_ci(req["headers"], "last-event-id", 400)
            except ProtocolErr as exc:
                return self._finish(exc.status, "application/json", compact_json({"error": exc.code, "detail": exc.detail}), sid=sess_hdr, ver=ver_str)
            if last_ev_id is not None:
                if not last_ev_id:
                    return self._finish(400, "application/json", compact_json({"error": "invalid_last_event_id", "detail": "empty Last-Event-ID"}), sid=sess_hdr, ver=ver_str)
                prefix = f"{sess_hdr}-"
                if last_ev_id.startswith(prefix) and _DIGITS_RE.match(last_ev_id[len(prefix) :]):
                    last_seq = int(last_ev_id[len(prefix) :])
                elif "-" not in last_ev_id and _DIGITS_RE.match(last_ev_id):
                    last_seq = int(last_ev_id)
                else:
                    return self._finish(400, "application/json", compact_json({"error": "invalid_last_event_id", "detail": "bad Last-Event-ID"}), sid=sess_hdr, ver=ver_str)
                events = [ev for ev, seq in zip(rec["sse_events"], rec["sse_seqs"]) if seq > last_seq]
            else:
                events = list(rec["sse_events"])
            return self._finish(200, "text/event-stream", format_sse_stream(events), sid=sess_hdr, ver=ver_str, headers=[{"name": "Cache-Control", "value": "no-cache"}], sse=events)

        if req["method"] == "DELETE":
            if sess_hdr is None:
                return self._finish(400, "application/json", compact_json({"error": "missing_session_id", "detail": "Mcp-Session-Id required"}))
            rec = self.sessions.get(sess_hdr)
            if rec is None or rec["terminated"]:
                return self._finish(404, "application/json", compact_json({"error": "session_error", "detail": "unknown or terminated session"}))
            ver_str = rec["version"]
            try:
                _validate_protocol_version_header(req["headers"], ver_str)
            except ProtocolErr as exc:
                return self._finish(exc.status, "application/json", compact_json({"error": exc.code, "detail": exc.detail}), sid=sess_hdr, ver=ver_str)
            rec["terminated"] = True
            rec["sse_events"] = []
            rec["sse_seqs"] = []
            rec["tasks"] = []
            rec["subscriptions"] = []
            return self._finish(204, "", "", sid=sess_hdr, ver=ver_str)

        # POST
        allows_batch = False
        if sess_hdr is not None:
            srec = self.sessions.get(sess_hdr)
            if srec is not None and not srec["terminated"] and not is_at_least_2025_06_18(srec["version"]):
                allows_batch = True
        try:
            is_batch, items = parse_jsonrpc_payload(req["body"], self.config["max_payload_bytes"], allows_batch)
        except JsonRpcErr as exc:
            return self._finish(exc.status, "application/json", self._rpc_err(None, exc.code, exc.detail))

        if not is_batch and items[0]["method"] == "initialize":
            if sess_hdr is not None:
                return self._finish(400, "application/json", self._rpc_err(items[0]["id"], -32600, "initialize must not carry Mcp-Session-Id"))
            negotiated = negotiate_proto_version(items[0]["init_protocol_version"] or PROTO_2025_11_25)
            sid = f"mcp-sess-{self.next_session_num}"
            self.next_session_num += 1
            self.sessions[sid] = {
                "session_id": sid,
                "version": negotiated,
                "next_seq": 1,
                "terminated": False,
                "sse_events": [],
                "sse_seqs": [],
                "tasks": [],
                "subscriptions": [],
            }
            caps: dict[str, Any] = {"tools": {"listChanged": True}, "prompts": {"listChanged": True}, "resources": {"subscribe": True, "listChanged": True}}
            if is_at_least_2025_11_25(negotiated):
                caps["tasks"] = {"list": {}, "cancel": {}, "requests": {"tools": {"call": {}}}}
            if negotiated == PROTO_2026_07_28:
                caps["extensions"] = {"io.modelcontextprotocol/tasks": {}, "io.modelcontextprotocol/subscriptions": {}}
            return self._finish(200, "application/json", self._rpc_res(items[0]["id"], {"protocolVersion": negotiated, "capabilities": caps, "serverInfo": {"name": "blood-mcp-http", "version": VERSION}}), sid=sid, ver=negotiated)

        if sess_hdr is None:
            return self._finish(400, "application/json", compact_json({"error": "missing_session_id", "detail": "Mcp-Session-Id required"}))
        rec = self.sessions.get(sess_hdr)
        if rec is None or rec["terminated"]:
            return self._finish(404, "application/json", compact_json({"error": "session_error", "detail": "unknown or terminated session"}))
        ver_str = rec["version"]
        try:
            _validate_protocol_version_header(req["headers"], ver_str)
        except ProtocolErr as exc:
            return self._finish(exc.status, "application/json", compact_json({"error": exc.code, "detail": exc.detail}), sid=sess_hdr, ver=ver_str)

        if not is_batch:
            rj, sse = self._dispatch_rpc_item(rec, items[0], now_ms)
            if sse is not None:
                return self._finish(200, "text/event-stream", format_sse_stream(sse), sid=sess_hdr, ver=ver_str, headers=[{"name": "Cache-Control", "value": "no-cache"}], sse=sse)
            if rj is not None:
                return self._finish(200, "application/json", rj, sid=sess_hdr, ver=ver_str)
            return self._finish(202, "", "", sid=sess_hdr, ver=ver_str)

        resps = []
        for it in items:
            rj, sse = self._dispatch_rpc_item(rec, it, now_ms)
            if rj is not None:
                resps.append(rj)
            elif sse:
                resps.append(sse[0]["data"])
        if not resps:
            return self._finish(202, "", "", sid=sess_hdr, ver=ver_str)
        return self._finish(200, "application/json", "[" + ",".join(resps) + "]", sid=sess_hdr, ver=ver_str)


def _normalize_req(obj: Any) -> dict[str, Any]:
    if type(obj) is not dict:
        raise InputFormatErr("HttpRequest must be a JSON object")
    extra = set(obj.keys()) - HTTP_REQ_FIELDS
    if extra:
        raise InputFormatErr(f"unknown HttpRequest field: {sorted(extra)[0]}")
    for k in ("method", "path", "headers", "body"):
        if k not in obj:
            raise InputFormatErr(f"missing HttpRequest field: {k}")
    if type(obj["method"]) is not str or type(obj["path"]) is not str or type(obj["body"]) is not str:
        raise InputFormatErr("HttpRequest method/path/body must be strings")
    if type(obj["headers"]) is not list:
        raise InputFormatErr("HttpRequest headers must be a list")
    for h in obj["headers"]:
        if type(h) is not dict or set(h.keys()) != HTTP_HDR_FIELDS or type(h["name"]) is not str or type(h["value"]) is not str:
            raise InputFormatErr("HttpHeader must be {name: str, value: str}")
    return {
        "method": obj["method"],
        "path": obj["path"],
        "headers": obj["headers"],
        "body": obj["body"],
        "now_ms": obj.get("now_ms", 0),
        "remote_is_loopback": obj.get("remote_is_loopback", True),
    }


def _response_ok(resp: dict[str, Any]) -> bool:
    if resp["status"] >= 400:
        return False
    if resp["content_type"] == "application/json" and resp["body"]:
        try:
            b = json.loads(resp["body"])
        except ValueError:
            return False
        if isinstance(b, dict) and "error" in b:
            return False
        if isinstance(b, list) and any(isinstance(x, dict) and "error" in x for x in b):
            return False
    return True


def _subst(obj: Any, sid: str | None, tid: str | None) -> Any:
    s = compact_json(obj)
    if sid:
        s = s.replace("{{SESSION_ID}}", sid)
    if tid:
        s = s.replace("{{TASK_ID}}", tid)
    return json.loads(s)


def sample_fixture() -> dict[str, Any]:
    hdrs_base = [
        {"name": "Host", "value": "127.0.0.1:8765"},
        {"name": "Origin", "value": "http://127.0.0.1:8765"},
        {"name": "Accept", "value": "application/json, text/event-stream"},
        {"name": "Content-Type", "value": "application/json"},
    ]
    hdrs_sess = hdrs_base + [
        {"name": "Mcp-Session-Id", "value": "mcp-sess-1"},
        {"name": "MCP-Protocol-Version", "value": PROTO_2026_07_28},
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "requests": [
            {
                "method": "POST",
                "path": "/mcp",
                "headers": hdrs_base,
                "body": compact_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": PROTO_2026_07_28}}),
                "now_ms": 1000,
                "remote_is_loopback": True,
            },
            {
                "method": "POST",
                "path": "/mcp",
                "headers": hdrs_sess,
                "body": compact_json({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                "now_ms": 1001,
                "remote_is_loopback": True,
            },
            {
                "method": "POST",
                "path": "/mcp",
                "headers": hdrs_sess,
                "body": compact_json({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "echo_validated", "arguments": {"message": "hello-mcp", "count": 3, "mode": "safe"}}}),
                "now_ms": 1002,
                "remote_is_loopback": True,
            },
            {
                "method": "POST",
                "path": "/mcp",
                "headers": hdrs_sess,
                "body": compact_json({"jsonrpc": "2.0", "id": 3, "method": "subscriptions/listen", "params": {"toolsListChanged": True, "includeTasks": True}}),
                "now_ms": 1003,
                "remote_is_loopback": True,
            },
            {
                "method": "POST",
                "path": "/mcp",
                "headers": hdrs_sess,
                "body": compact_json({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "approval_task", "arguments": {"action": "deploy"}, "task": {"ttl": 5000}}}),
                "now_ms": 1004,
                "remote_is_loopback": True,
            },
            {
                "method": "POST",
                "path": "/mcp",
                "headers": hdrs_sess,
                "body": compact_json({"jsonrpc": "2.0", "id": 5, "method": "tasks/update", "params": {"taskId": "task-mcp-sess-1-1", "input": {"approved": True, "reason": "verified"}}}),
                "now_ms": 1005,
                "remote_is_loopback": True,
            },
            {
                "method": "GET",
                "path": "/mcp",
                "headers": [
                    {"name": "Host", "value": "127.0.0.1:8765"},
                    {"name": "Accept", "value": "text/event-stream"},
                    {"name": "Mcp-Session-Id", "value": "mcp-sess-1"},
                    {"name": "MCP-Protocol-Version", "value": PROTO_2026_07_28},
                    {"name": "Last-Event-ID", "value": "mcp-sess-1-1"},
                ],
                "body": "",
                "now_ms": 1006,
                "remote_is_loopback": True,
            },
            {
                "method": "DELETE",
                "path": "/mcp",
                "headers": [
                    {"name": "Host", "value": "127.0.0.1:8765"},
                    {"name": "Mcp-Session-Id", "value": "mcp-sess-1"},
                    {"name": "MCP-Protocol-Version", "value": PROTO_2026_07_28},
                ],
                "body": "",
                "now_ms": 1007,
                "remote_is_loopback": True,
            },
        ],
    }


def verify_stdin(raw_text: str) -> tuple[dict[str, Any], int]:
    raw_bytes = raw_text.encode("utf-8")
    if len(raw_bytes) > MAX_PAYLOAD_BYTES:
        raise InputFormatErr(f"input exceeds {MAX_PAYLOAD_BYTES} byte limit")
    if not raw_text.strip():
        raise InputFormatErr("empty stdin")

    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    docs: list[Any] = []
    try:
        single_doc = parse_strict_json_str(raw_text)
        docs = [single_doc]
    except ValueError:
        if len(lines) <= 1:
            raise
        for ln in lines:
            docs.append(parse_strict_json_str(ln))

    results: list[dict[str, Any]] = []
    if len(docs) == 1 and type(docs[0]) is dict and "requests" in docs[0]:
        doc = docs[0]
        if type(doc["requests"]) is not list or not doc["requests"]:
            raise InputFormatErr("requests must be a non-empty array")
        eng = McpHttpVerifierEngine()
        for idx, item in enumerate(doc["requests"]):
            req = _normalize_req(item)
            resp = eng.handle_http(req)
            ok = _response_ok(resp)
            results.append({"index": idx, "status": resp["status"], "ok": ok, "content_type": resp["content_type"]})
    else:
        eng = McpHttpVerifierEngine()
        for idx, item in enumerate(docs):
            if type(item) is dict and "req" in item:
                # Workload item
                eng_item = McpHttpVerifierEngine()
                sid = None
                tid = None
                for sr in item.get("setup", []):
                    sreq = _normalize_req(_subst(sr, sid, tid))
                    sresp = eng_item.handle_http(sreq)
                    if sresp.get("session_id"):
                        sid = sresp["session_id"]
                    if sresp.get("body") and '"taskId"' in sresp["body"]:
                        try:
                            t = json.loads(sresp["body"]).get("result", {}).get("task", {})
                            if "taskId" in t:
                                tid = t["taskId"]
                        except ValueError:
                            pass
                req = _normalize_req(_subst(item["req"], sid, tid))
                resp = eng_item.handle_http(req)
                ok = _response_ok(resp)
                exp_status = item.get("expected_status")
                exp_ok = item.get("expected_ok")
                matched = True
                if exp_status is not None and resp["status"] != exp_status:
                    matched = False
                if exp_ok is not None and ok != exp_ok:
                    matched = False
                results.append(
                    {
                        "id": item.get("id", f"item_{idx}"),
                        "status": resp["status"],
                        "ok": matched,
                        "response_ok": ok,
                    }
                )
            else:
                req = _normalize_req(item)
                resp = eng.handle_http(req)
                ok = _response_ok(resp)
                results.append({"index": idx, "status": resp["status"], "ok": ok, "content_type": resp["content_type"]})

    passed = sum(1 for r in results if r["ok"])
    failed = len(results) - passed
    verdict = "PASS" if failed == 0 else "FAIL"
    out = {
        "schema_version": SCHEMA_VERSION,
        "skill_version": VERSION,
        "verdict": verdict,
        "total": len(results),
        "passed": passed,
        "failed": failed,
        "results": results,
        "evidence_limit": "Offline MCP Streamable HTTP protocol check only; does not bind sockets or prove remote peer identity.",
    }
    return out, (0 if failed == 0 else 1)


def run_demo() -> dict[str, Any]:
    tests: list[dict[str, Any]] = []

    def check(name: str, ok: bool) -> None:
        tests.append({"test": name, "pass": bool(ok)})

    def h(host: str | None = "127.0.0.1:8765", origin: str | None = "http://127.0.0.1:8765", accept: str | None = "application/json, text/event-stream", ct: str | None = "application/json", sid: str | None = None, ver: str | None = None) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        if host is not None:
            out.append({"name": "Host", "value": host})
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

    # 1. Example fixture passes end-to-end
    ex_res, ex_code = verify_stdin(compact_json(sample_fixture()))
    check("Example 2026-07-28 session fixture passes all 8 requests", ex_code == 0 and ex_res["verdict"] == "PASS")

    eng = McpHttpVerifierEngine()

    # 2. Adversarial HTTP security checks
    check("Unknown path returns 404", eng.handle_http({"method": "GET", "path": "/wrong", "headers": h(accept="text/event-stream", ct=None), "body": ""})["status"] == 404)
    r405 = eng.handle_http({"method": "PUT", "path": "/mcp", "headers": h(accept=None, ct=None), "body": ""})
    check("PUT /mcp returns 405 with Allow header", r405["status"] == 405 and any(x["name"] == "Allow" for x in r405["headers"]))
    check("Evil Origin returns 403", eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(origin="https://evil.example"), "body": '{"jsonrpc":"2.0","id":1,"method":"ping"}'})["status"] == 403)
    check("Origin null returns 403", eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(origin="null"), "body": '{"jsonrpc":"2.0","id":1,"method":"ping"}'})["status"] == 403)
    check("Evil Host returns 403", eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(host="evil.example:8765"), "body": '{"jsonrpc":"2.0","id":1,"method":"ping"}'})["status"] == 403)
    check("Accept without text/event-stream returns 406", eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(accept="application/json"), "body": '{"jsonrpc":"2.0","id":1,"method":"ping"}'})["status"] == 406)
    check("Accept text/event-stream;q=0 returns 406", eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(accept="application/json, text/event-stream;q=0"), "body": '{"jsonrpc":"2.0","id":1,"method":"ping"}'})["status"] == 406)
    check("Wrong Content-Type returns 415", eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(ct="text/plain"), "body": '{"jsonrpc":"2.0","id":1,"method":"ping"}'})["status"] == 415)
    check("Oversized >1 MiB payload returns 413", eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(), "body": '{"x":"' + ("a" * (MAX_PAYLOAD_BYTES + 8)) + '"}'})["status"] == 413)

    # 3. Strict JSON-RPC rejections
    r_dup = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(), "body": '{"jsonrpc":"2.0","id":1,"\\u006dethod":"ping","method":"ping"}'})
    check("Unicode-escaped duplicate key rejected with 400 / -32700", r_dup["status"] == 400 and "-32700" in r_dup["body"])
    r_nan = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(), "body": '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}'})
    check("NaN literal rejected with 400 / -32700", r_nan["status"] == 400 and "-32700" in r_nan["body"])

    # 4. 2025-03-26 batching vs 2026-07-28 batch rejection & header requirement
    r_i03 = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(), "body": '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}'})
    sid03 = r_i03["session_id"]
    r_b03 = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(sid=sid03), "body": '[{"jsonrpc":"2.0","id":2,"method":"ping"},{"jsonrpc":"2.0","method":"notifications/initialized"}]'})
    check("2025-03-26 allows batching and omitted MCP-Protocol-Version", r_b03["status"] == 200 and r_b03["body"].startswith("["))

    r_i26 = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(), "body": '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28"}}'})
    sid26 = r_i26["session_id"]
    r_missing_ver = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(sid=sid26), "body": '{"jsonrpc":"2.0","id":2,"method":"ping"}'})
    check("2026-07-28 rejects missing MCP-Protocol-Version with 400", r_missing_ver["status"] == 400)
    r_b26 = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(sid=sid26, ver=PROTO_2026_07_28), "body": '[{"jsonrpc":"2.0","id":2,"method":"ping"}]'})
    check("2026-07-28 rejects JSON-RPC batching with 400", r_b26["status"] == 400)

    # 5. Schema validation & task transitions & cross-session isolation
    r_schema_bad = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(sid=sid26, ver=PROTO_2026_07_28), "body": '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"echo_validated","arguments":{"message":"hi","count":true,"mode":"fast"}}}'})
    check("Boolean rejected for integer schema field (-32602)", r_schema_bad["status"] == 200 and "-32602" in r_schema_bad["body"])

    r_task = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(sid=sid26, ver=PROTO_2026_07_28), "body": '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"approval_task","arguments":{"action":"deploy"},"task":{"ttl":5000}}}'})
    tid = json.loads(r_task["body"])["result"]["task"]["taskId"]
    r_cross = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(sid=sid03), "body": compact_json({"jsonrpc": "2.0", "id": 9, "method": "tasks/get", "params": {"taskId": tid}})})
    check("Cross-session tasks/get isolated and rejected (-32602)", r_cross["status"] == 200 and "-32602" in r_cross["body"])

    r_upd = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(sid=sid26, ver=PROTO_2026_07_28), "body": compact_json({"jsonrpc": "2.0", "id": 5, "method": "tasks/update", "params": {"taskId": tid, "input": {"approved": True, "reason": "ok!"}}})})
    check("tasks/update transitions input_required -> completed", r_upd["status"] == 200 and '"completed"' in r_upd["body"])
    r_ill = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(sid=sid26, ver=PROTO_2026_07_28), "body": compact_json({"jsonrpc": "2.0", "id": 6, "method": "tasks/cancel", "params": {"taskId": tid}})})
    check("Illegal terminal transition completed -> cancelled rejected (-32602)", r_ill["status"] == 200 and "-32602" in r_ill["body"])

    # 6. Terminated session reuse -> 404
    r_del = eng.handle_http({"method": "DELETE", "path": "/mcp", "headers": h(accept=None, ct=None, sid=sid26, ver=PROTO_2026_07_28), "body": ""})
    r_reuse = eng.handle_http({"method": "POST", "path": "/mcp", "headers": h(sid=sid26, ver=PROTO_2026_07_28), "body": '{"jsonrpc":"2.0","id":7,"method":"ping"}'})
    check("DELETE /mcp returns 204 and reuse returns 404", r_del["status"] == 204 and r_reuse["status"] == 404)

    return {
        "version": VERSION,
        "schema_version": SCHEMA_VERSION,
        "demo": "blood-mcp-http offline Streamable HTTP verification suite",
        "python": sys.version.split()[0],
        "tests": tests,
        "passed": sum(1 for t in tests if t["pass"]),
        "total": len(tests),
        "boundary": "Offline synthetic verification only; zero network calls, zero external credentials.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["example", "verify", "demo"])
    args = parser.parse_args()

    if args.command == "example":
        print(json.dumps(sample_fixture(), indent=2, sort_keys=True))
        return 0

    if args.command == "verify":
        raw = sys.stdin.read(MAX_PAYLOAD_BYTES + 1)
        if len(raw.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            print(compact_json({"verdict": "FAIL", "error": f"input exceeds {MAX_PAYLOAD_BYTES} byte limit"}))
            return 2
        try:
            out, code = verify_stdin(raw)
        except (InputFormatErr, ProtocolErr, ValueError) as exc:
            print(compact_json({"verdict": "FAIL", "error": str(exc)}))
            return 2
        print(json.dumps(out, indent=2, sort_keys=True))
        return code

    out = run_demo()
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out["passed"] == out["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
