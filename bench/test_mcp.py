#!/usr/bin/env python3
"""Black-box acceptance tests for mcp_stdio.py launched via `python3 -I mcp_stdio.py`."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
MCP_SCRIPT = REPO_ROOT / "mcp_stdio.py"
MAX_LINE_BYTES = 1_048_576
SENTINEL_ENV_KEY = "BLOOD_MCP_HTTP_TEST_SECRET"
SENTINEL_ENV_VAL = "SENTINEL_SECRET_VALUE_98765"

FORBIDDEN_LEAK_SUBSTRINGS = (
    "/Users/",
    "/private/",
    "/tmp/",
    "/var/",
    "/blood-mcp-http",
    "scratch/blood-mcp-http",
    "mcp_stdio",
    ".py",
    "Traceback",
    'File "',
    "os.environ",
    SENTINEL_ENV_KEY,
    SENTINEL_ENV_VAL,
)
ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:)?(?:/[^/\s\"']+){2,}")


def assert_no_leaks(text: str, context: str) -> None:
    for forbidden in FORBIDDEN_LEAK_SUBSTRINGS:
        if forbidden in text:
            raise AssertionError(f"Leak ({forbidden!r}) in {context}: {text!r}")
    if ABS_PATH_RE.search(text):
        raise AssertionError(f"Filesystem-like path leaked in {context}: {text!r}")


def check_error_response_safety(resp: dict[str, Any], context: str) -> None:
    if "error" in resp:
        err = resp["error"]
        assert isinstance(err, dict), f"{context}: error must be object"
        msg = err.get("message", "")
        assert isinstance(msg, str) and msg.strip(), f"{context}: empty error.message"
        assert_no_leaks(msg, f"{context} JSON-RPC error.message")
        assert_no_leaks(json.dumps(err), f"{context} JSON-RPC error")
    result = resp.get("result")
    if isinstance(result, dict) and result.get("isError") is True:
        content = result.get("content", [])
        assert isinstance(content, list) and len(content) >= 1, f"{context}: missing error content"
        for item in content:
            assert isinstance(item, dict) and isinstance(item.get("text"), str)
            assert_no_leaks(item["text"], f"{context} isError content")


class McpClient:
    def __init__(self, extra_env: dict[str, str] | None = None) -> None:
        env = os.environ.copy()
        env["BLOOD_TOOLCHAIN_AUTO"] = "0"
        env["BLOOD_OFFLINE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env[SENTINEL_ENV_KEY] = SENTINEL_ENV_VAL
        if extra_env:
            env.update(extra_env)

        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(MCP_SCRIPT)],
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

    def send_raw(self, raw_bytes: bytes) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(raw_bytes)
        self.proc.stdin.flush()

    def send_json(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("utf-8") + b"\n"
        self.send_raw(line)

    def recv_json(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        raw = self.proc.stdout.readline()
        if not raw:
            stderr = self.proc.stderr.read().decode("utf-8", errors="replace") if self.proc.stderr else ""
            raise AssertionError(f"Unexpected EOF from mcp_stdio.py (rc={self.proc.poll()}, stderr={stderr!r})")
        resp = json.loads(raw.decode("utf-8"))
        assert isinstance(resp, dict), f"Expected JSON object response, got {type(resp)}"
        check_error_response_safety(resp, "recv_json")
        return resp

    def request(self, obj: dict[str, Any]) -> dict[str, Any]:
        self.send_json(obj)
        return self.recv_json()

    def close(self) -> tuple[int, str]:
        if self.proc.stdin is not None and not self.proc.stdin.closed:
            self.proc.stdin.close()
        stdout_rem = self.proc.stdout.read() if self.proc.stdout is not None else b""
        stderr_rem = self.proc.stderr.read() if self.proc.stderr is not None else b""
        rc = self.proc.wait(timeout=10)
        assert stdout_rem == b"", f"Unexpected trailing stdout bytes after tests: {stdout_rem!r}"
        return rc, stderr_rem.decode("utf-8", errors="replace")


def parse_tool_result(resp: dict[str, Any], expected_id: Any) -> tuple[bool, Any]:
    assert resp.get("jsonrpc") == "2.0"
    assert resp.get("id") == expected_id
    assert "result" in resp, f"Expected result in response, got {resp!r}"
    res = resp["result"]
    assert isinstance(res, dict)
    is_err = bool(res.get("isError"))
    content = res.get("content")
    assert isinstance(content, list) and len(content) == 1
    assert content[0].get("type") == "text"
    text = content[0].get("text")
    assert isinstance(text, str)
    if is_err:
        return True, text
    return False, json.loads(text)


def make_http_req(
    method: str,
    body: str,
    *,
    path: str = "/mcp",
    origin: str | None = None,
    session_id: str | None = None,
    protocol_version: str | None = None,
    now_ms: int = 1000,
) -> dict[str, Any]:
    hdrs = [
        {"name": "Host", "value": "127.0.0.1:8765"},
        {"name": "Accept", "value": "application/json, text/event-stream"},
        {"name": "Content-Type", "value": "application/json"},
    ]
    if origin is not None:
        hdrs.append({"name": "Origin", "value": origin})
    if session_id is not None:
        hdrs.append({"name": "Mcp-Session-Id", "value": session_id})
    if protocol_version is not None:
        hdrs.append({"name": "MCP-Protocol-Version", "value": protocol_version})
    return {
        "method": method,
        "path": path,
        "headers": hdrs,
        "body": body,
        "now_ms": now_ms,
        "remote_is_loopback": True,
    }


def test_handshake_and_tools_list(client: McpClient) -> None:
    init_resp = client.request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2026-07-28",
                "capabilities": {},
                "clientInfo": {"name": "test-mcp", "version": "0.1.0"},
            },
        }
    )
    assert init_resp["id"] == 1
    init_res = init_resp["result"]
    assert init_res["protocolVersion"] == "2026-07-28"
    assert init_res["serverInfo"]["name"] == "blood-mcp-http"
    version = json.loads((REPO_ROOT / "manifest.json").read_text())["version"]
    assert init_res["serverInfo"]["version"] == version
    assert json.loads((REPO_ROOT / "server.json").read_text())["version"] == version
    for member in ("core", "cli"):
        package = (REPO_ROOT / member / "package.blood").read_text()
        assert re.findall(r'^\s*version:\s*"([^"]+)"', package, re.MULTILINE) == [version], member
    assert "tools" in init_res["capabilities"]

    # Notification must emit zero output
    client.send_json({"jsonrpc": "2.0", "method": "notifications/initialized"})

    ping_resp = client.request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    list_resp = client.request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert list_resp["id"] == 3
    tools = list_resp["result"]["tools"]
    assert len(tools) == 3
    by_name = {t["name"]: t for t in tools}
    assert set(by_name.keys()) == {"mcp_http_validate", "mcp_http_dispatch", "mcp_http_conformance"}

    for name, tool in by_name.items():
        schema = tool["inputSchema"]
        assert schema["type"] == "object", f"{name}: schema type must be object"
        assert schema["additionalProperties"] is False, f"{name}: additionalProperties must be False"
        for prop_name in schema.get("properties", {}):
            assert "path" not in prop_name.lower(), f"{name}: unexpected path-like property {prop_name}"


def test_valid_tools(client: McpClient) -> None:
    # 1. mcp_http_validate: http (valid + forbidden Origin)
    is_err, data = parse_tool_result(
        client.request(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_validate",
                    "arguments": {
                        "kind": "http",
                        "req": make_http_req("POST", '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28"}}'),
                    },
                },
            }
        ),
        10,
    )
    assert not is_err and data["ok"] is True and data["status"] == 200

    is_err, data = parse_tool_result(
        client.request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_validate",
                    "arguments": {
                        "kind": "http",
                        "req": make_http_req("POST", '{"jsonrpc":"2.0","id":1,"method":"ping"}', origin="https://evil.example"),
                    },
                },
            }
        ),
        11,
    )
    assert not is_err and data["ok"] is False and data["status"] == 403

    # 2. mcp_http_validate: jsonrpc (2025-03-26 batch allowed vs 2026-07-28 batch rejected)
    is_err, data = parse_tool_result(
        client.request(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_validate",
                    "arguments": {
                        "kind": "jsonrpc",
                        "protocol_version": "2025-03-26",
                        "payload_json": '[{"jsonrpc":"2.0","id":1,"method":"ping"}]',
                    },
                },
            }
        ),
        12,
    )
    assert not is_err and data["valid"] is True and data["kind"] == "batch"

    is_err, data = parse_tool_result(
        client.request(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_validate",
                    "arguments": {
                        "kind": "jsonrpc",
                        "protocol_version": "2026-07-28",
                        "payload_json": '[{"jsonrpc":"2.0","id":1,"method":"ping"}]',
                    },
                },
            }
        ),
        13,
    )
    assert not is_err and data["valid"] is False and data["code"] == -32600

    # 3. mcp_http_validate: schema (valid + invalid)
    schema_str = '{"type":"object","required":["n"],"additionalProperties":false,"properties":{"n":{"type":"integer","minimum":1}}}'
    is_err, data = parse_tool_result(
        client.request(
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_validate",
                    "arguments": {"kind": "schema", "schema_json": schema_str, "instance_json": '{"n":5}'},
                },
            }
        ),
        14,
    )
    assert not is_err and data["valid"] is True

    is_err, data = parse_tool_result(
        client.request(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_validate",
                    "arguments": {"kind": "schema", "schema_json": schema_str, "instance_json": '{"n":1.5}'},
                },
            }
        ),
        15,
    )
    assert not is_err and data["valid"] is False

    # 4. mcp_http_dispatch: reset + initialize + tools/call
    is_err, init_http = parse_tool_result(
        client.request(
            {
                "jsonrpc": "2.0",
                "id": 16,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_dispatch",
                    "arguments": {
                        "reset_before": True,
                        "req": make_http_req("POST", '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28"}}'),
                    },
                },
            }
        ),
        16,
    )
    assert not is_err and init_http["status"] == 200
    sid = init_http["session_id"]
    assert isinstance(sid, str) and sid

    is_err, batch_disp = parse_tool_result(
        client.request(
            {
                "jsonrpc": "2.0",
                "id": 17,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_dispatch",
                    "arguments": {
                        "requests": [
                            make_http_req(
                                "POST",
                                '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"echo_validated","arguments":{"message":"ok","count":2,"mode":"fast"}}}',
                                session_id=sid,
                                protocol_version="2026-07-28",
                            )
                        ]
                    },
                },
            }
        ),
        17,
    )
    assert not is_err and len(batch_disp["responses"]) == 1 and batch_disp["responses"][0]["status"] == 200

    # 5. mcp_http_conformance
    is_err, conf = parse_tool_result(
        client.request(
            {
                "jsonrpc": "2.0",
                "id": 18,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_conformance",
                    "arguments": {"reset_before": True},
                },
            }
        ),
        18,
    )
    assert not is_err and conf["passed"] is True and conf["failed"] == 0 and conf["total"] >= 10


def test_strict_json_rejections(client: McpClient) -> None:
    bad_raw_lines = [
        b'{"jsonrpc":"2.0","id":20,"id":21,"method":"ping"}\n',
        b'{"jsonrpc":"2.0","\\u0069d":22,"id":23,"method":"ping"}\n',
        b'{"jsonrpc":"2.0","id":24,"method":"ping","extra":{"\\u0061":1,"a":2}}\n',
        b'{"jsonrpc":"2.0","id":25,"method":"ping","nan":NaN}\n',
        b'{"jsonrpc":"2.0","id":26,"method":"ping","inf":Infinity}\n',
        b'{"jsonrpc":"2.0","id":27,"method":"ping","ninf":-Infinity}\n',
        b'{"jsonrpc":"2.0","id":28,"method":\n',
        b'\xff\xfe{"jsonrpc":"2.0","id":29,"method":"ping"}\n',
    ]
    for idx, line in enumerate(bad_raw_lines):
        client.send_raw(line)
        resp = client.recv_json()
        assert "error" in resp, f"Case {idx}: expected JSON-RPC error, got {resp!r}"
        assert resp["error"]["code"] == -32700, f"Case {idx}: expected -32700, got {resp!r}"

    ping_resp = client.request({"jsonrpc": "2.0", "id": 30, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 30, "result": {}}


def test_oversized_line_and_recovery(client: McpClient) -> None:
    prefix = b'{"jsonrpc":"2.0","id":40,"method":"ping","pad":"'
    suffix = b'"}\n'
    pad_len = (MAX_LINE_BYTES + 256) - len(prefix) - len(suffix)
    oversized = prefix + (b"x" * pad_len) + suffix
    assert len(oversized) > MAX_LINE_BYTES

    client.send_raw(oversized)
    resp = client.recv_json()
    assert "error" in resp and resp["error"]["code"] == -32600

    ping_resp = client.request({"jsonrpc": "2.0", "id": 41, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 41, "result": {}}


def test_schema_violations_and_errors(client: McpClient) -> None:
    violation_calls = [
        # additionalProperties violation with path smuggling attempt
        (
            50,
            {
                "name": "mcp_http_conformance",
                "arguments": {"reset_before": False, "path": "/nonexistent/test/.ssh/id_rsa"},
            },
        ),
        # additionalProperties violation on mcp_http_validate
        (
            51,
            {
                "name": "mcp_http_validate",
                "arguments": {"kind": "schema", "schema_json": "{}", "instance_json": "{}", "extra": "/tmp/secret"},
            },
        ),
        # missing required 'kind'
        (
            52,
            {
                "name": "mcp_http_validate",
                "arguments": {"schema_json": "{}", "instance_json": "{}"},
            },
        ),
        # unknown tool
        (
            53,
            {
                "name": "read_local_file",
                "arguments": {"path": "/etc/passwd"},
            },
        ),
        # non-object argument
        (
            54,
            {
                "name": "mcp_http_dispatch",
                "arguments": "not-an-object",
            },
        ),
        # both req and requests provided
        (
            55,
            {
                "name": "mcp_http_dispatch",
                "arguments": {"req": {}, "requests": [{}]},
            },
        ),
    ]

    for req_id, params in violation_calls:
        resp = client.request(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": params,
            }
        )
        is_err, err_text = parse_tool_result(resp, req_id)
        assert is_err is True, f"req_id={req_id}: expected isError=True, got {resp!r}"
        assert_no_leaks(err_text, f"schema violation req_id={req_id}")

    unknown_method = client.request({"jsonrpc": "2.0", "id": 56, "method": "nonexistent/method"})
    assert unknown_method["error"]["code"] == -32601


def test_backend_unavailable_no_path_leak() -> None:
    client = McpClient(extra_env={"BLOOD_MCP_HTTP_BIN": "/nonexistent/missing/blood-mcp-http"})
    try:
        resp = client.request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_conformance",
                    "arguments": {},
                },
            }
        )
        is_err, err_text = parse_tool_result(resp, 1)
        assert is_err is True
        assert_no_leaks(err_text, "backend unavailable")
    finally:
        rc, stderr = client.close()
        assert rc == 0, f"mcp_stdio exited with {rc}, stderr={stderr!r}"
        assert_no_leaks(stderr, "backend unavailable stderr")


def test_rate_limit_exhaustion() -> None:
    client = McpClient()
    try:
        start = time.monotonic()
        for i in range(60):
            resp = client.request(
                {
                    "jsonrpc": "2.0",
                    "id": 1000 + i,
                    "method": "tools/call",
                    "params": {
                        "name": "mcp_http_validate",
                        "arguments": {"kind": "schema", "schema_json": "{\"type\":\"object\"}", "instance_json": "{}"},
                    },
                }
            )
            is_err, data = parse_tool_result(resp, 1000 + i)
            assert not is_err, f"Call {i + 1}/60 unexpectedly failed: {data!r}"
            assert data["valid"] is True

        elapsed = time.monotonic() - start
        assert elapsed < 9.5, f"60 calls took {elapsed:.2f}s (exceeded 10s sliding window)"

        denied_resp = client.request(
            {
                "jsonrpc": "2.0",
                "id": 1060,
                "method": "tools/call",
                "params": {
                    "name": "mcp_http_validate",
                    "arguments": {"kind": "schema", "schema_json": "{\"type\":\"object\"}", "instance_json": "{}"},
                },
            }
        )
        is_err, err_text = parse_tool_result(denied_resp, 1060)
        assert is_err is True, f"61st call should be rate-limited, got {denied_resp!r}"
        assert "rate limit" in err_text.lower()
        assert_no_leaks(err_text, "rate limit denial")
    finally:
        rc, stderr = client.close()
        assert rc == 0, f"mcp_stdio exited with {rc}, stderr={stderr!r}"
        assert_no_leaks(stderr, "rate limit stderr")


def main() -> int:
    before_pycache = set(REPO_ROOT.rglob("__pycache__"))
    before_pyc = set(REPO_ROOT.rglob("*.pyc"))

    tests_passed = 0
    client = McpClient()
    try:
        test_handshake_and_tools_list(client)
        print("[PASS] handshake + tools/list (3 tools, additionalProperties: false, zero path args)")
        tests_passed += 1

        test_valid_tools(client)
        print("[PASS] mcp_http_validate (http/jsonrpc/schema), mcp_http_dispatch, mcp_http_conformance")
        tests_passed += 1

        test_strict_json_rejections(client)
        print("[PASS] strict JSON rejections (duplicate keys, \\u0061 vs a, NaN/Infinity/-Infinity, truncated, non-UTF-8)")
        tests_passed += 1

        test_oversized_line_and_recovery(client)
        print("[PASS] >1 MiB line rejection + subsequent valid line recovery on same stdio stream")
        tests_passed += 1

        test_schema_violations_and_errors(client)
        print("[PASS] schema violations (additionalProperties, missing required, unknown tool) -> isError: true")
        tests_passed += 1
    finally:
        rc, stderr = client.close()
        assert rc == 0, f"mcp_stdio exited with {rc}, stderr={stderr!r}"
        assert_no_leaks(stderr, "main client stderr")

    test_backend_unavailable_no_path_leak()
    print("[PASS] backend error leak check (zero paths, tracebacks, or env vars)")
    tests_passed += 1

    test_rate_limit_exhaustion()
    print("[PASS] sliding-window rate limit (>60 calls / 10s) -> isError: true denial")
    tests_passed += 1

    after_pycache = set(REPO_ROOT.rglob("__pycache__"))
    after_pyc = set(REPO_ROOT.rglob("*.pyc"))
    new_pycache = after_pycache - before_pycache
    new_pyc = after_pyc - before_pyc
    assert not new_pycache, f"New __pycache__ directories created during test: {sorted(new_pycache)}"
    assert not new_pyc, f"New .pyc files created during test: {sorted(new_pyc)}"
    print("[PASS] zero new __pycache__ or *.pyc artifacts created during test run")
    tests_passed += 1

    print(f"\nALL {tests_passed} MCP BLACK-BOX ACCEPTANCE SUITES PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
