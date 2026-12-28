#!/usr/bin/env python3
"""Black-box integration and crash-isolation tests for host/http_bridge.py (python3 -I)."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_SCRIPT = REPO_ROOT / "host" / "http_bridge.py"
BIN_PATH = REPO_ROOT / "cli" / "blood-mcp-http"
MAX_PAYLOAD_BYTES = 1_048_576
LISTENING_RE = re.compile(r"^listening on http://\[?([^\]:]+)\]?:(\d+)/mcp$")


def _subproc_env() -> dict[str, str]:
    env = os.environ.copy()
    env["BLOOD_TOOLCHAIN_AUTO"] = "0"
    env["BLOOD_OFFLINE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def send_http_raw(
    host: str,
    port: int,
    method: str,
    path: str,
    headers: list[tuple[str, str]],
    body_bytes: bytes = b"",
    auto_content_length: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    lines = [f"{method} {path} HTTP/1.1"]
    has_cl = any(k.lower() == "content-length" for k, _ in headers)
    for k, v in headers:
        lines.append(f"{k}: {v}")
    if method == "POST" and auto_content_length and not has_cl:
        lines.append(f"Content-Length: {len(body_bytes)}")
    lines.append("Connection: close")
    payload = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body_bytes

    with socket.create_connection((host, port), timeout=10.0) as sock:
        sock.settimeout(10.0)
        try:
            sock.sendall(payload)
        except OSError:
            # Server may close immediately after sending 413/400 on huge header.
            pass
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(65536)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)

    raw = b"".join(chunks)
    sep = raw.find(b"\r\n\r\n")
    assert sep != -1, f"Malformed HTTP response: {raw[:200]!r}"
    head = raw[:sep].decode("iso-8859-1").split("\r\n")
    status = int(head[0].split(" ", 2)[1])
    hdr_map: dict[str, str] = {}
    for line in head[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdr_map[k.strip().lower()] = v.strip()
    return status, hdr_map, raw[sep + 4 :]


def find_child_worker_pids(parent_pid: int) -> list[int]:
    out = subprocess.check_output(
        ["ps", "-axo", "pid=,ppid=,command="],
        text=True,
        env=_subproc_env(),
    )
    pids: list[int] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        cmd = parts[2]
        if ppid == parent_pid and "blood-mcp-http" in cmd:
            pids.append(pid)
    return pids


class LiveBridge:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(BRIDGE_SCRIPT), "--host", "127.0.0.1", "--port", "0", "--bin", str(BIN_PATH)],
            cwd=str(REPO_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_subproc_env(),
        )
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline().decode("utf-8", errors="replace").strip()
        m = LISTENING_RE.match(line)
        if not m:
            stderr = self.proc.stderr.read().decode("utf-8", errors="replace") if self.proc.stderr else ""
            self.close()
            raise RuntimeError(f"Bridge failed to start: stdout={line!r}, stderr={stderr!r}")
        self.host = m.group(1)
        self.port = int(m.group(2))

    def request(
        self,
        method: str,
        path: str,
        headers: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        auto_content_length: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = [("Host", f"{self.host}:{self.port}")]
        if headers:
            hdrs.extend(headers)
        return send_http_raw(self.host, self.port, method, path, hdrs, body, auto_content_length=auto_content_length)

    def close(self) -> tuple[int, str]:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
        stderr = self.proc.stderr.read().decode("utf-8", errors="replace") if self.proc.stderr else ""
        return self.proc.returncode or 0, stderr


def test_non_loopback_rejected() -> None:
    for bad_host in ("0.0.0.0", "192.168.1.50", "example.com"):
        proc = subprocess.run(
            [sys.executable, "-I", str(BRIDGE_SCRIPT), "--host", bad_host, "--port", "0", "--bin", str(BIN_PATH)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            env=_subproc_env(),
            timeout=5.0,
        )
        assert proc.returncode != 0, f"Non-loopback host {bad_host} should have been rejected"
        assert "loopback" in proc.stderr.lower(), f"Expected loopback error for {bad_host}, got {proc.stderr!r}"


def test_bridge_endpoints_and_guards(bridge: LiveBridge) -> None:
    # 1. GET /healthz
    st, hdrs, body = bridge.request("GET", "/healthz")
    assert st == 200 and hdrs.get("content-type") == "application/json"
    hz = json.loads(body.decode("utf-8"))
    assert hz == {"ok": True, "respawns": 0}, f"Unexpected /healthz: {hz!r}"

    # 2. Invalid Content-Length -> 400
    bad_cl_cases = [
        [("Accept", "application/json, text/event-stream"), ("Content-Type", "application/json"), ("Content-Length", "-1")],
        [("Accept", "application/json, text/event-stream"), ("Content-Type", "application/json"), ("Content-Length", "abc")],
        [
            ("Accept", "application/json, text/event-stream"),
            ("Content-Type", "application/json"),
            ("Content-Length", "2"),
            ("Content-Length", "2"),
        ],
        [("Accept", "application/json, text/event-stream"), ("Content-Type", "application/json")],  # missing CL on POST
        [("Accept", "application/json, text/event-stream"), ("Content-Type", "application/json"), ("Transfer-Encoding", "chunked")],
    ]
    for idx, extra_hdrs in enumerate(bad_cl_cases):
        st, _, _ = bridge.request("POST", "/mcp", headers=extra_hdrs, body=b"{}", auto_content_length=False)
        assert st == 400, f"Bad Content-Length case #{idx} returned {st} instead of 400"

    # 3. >1 MiB payload -> 413
    oversized = b'{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + (b"x" * (MAX_PAYLOAD_BYTES + 128)) + b'"}'
    assert len(oversized) > MAX_PAYLOAD_BYTES
    st_413, _, _ = bridge.request(
        "POST",
        "/mcp",
        headers=[("Accept", "application/json, text/event-stream"), ("Content-Type", "application/json")],
        body=oversized,
    )
    assert st_413 == 413, f">1 MiB payload returned {st_413} instead of 413"

    # 4. POST /mcp initialize + tools/call + subscriptions/listen + GET /mcp SSE + DELETE /mcp
    init_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2026-07-28", "capabilities": {}, "clientInfo": {"name": "bridge-test", "version": "1.0"}},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    st, hdrs, body = bridge.request(
        "POST",
        "/mcp",
        headers=[("Accept", "application/json, text/event-stream"), ("Content-Type", "application/json")],
        body=init_body,
    )
    assert st == 200
    sid = hdrs.get("mcp-session-id")
    assert sid and hdrs.get("mcp-protocol-version") == "2026-07-28"

    call_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "echo_validated", "arguments": {"message": "hello-bridge", "count": 7, "mode": "safe"}},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    st, _, body = bridge.request(
        "POST",
        "/mcp",
        headers=[
            ("Accept", "application/json, text/event-stream"),
            ("Content-Type", "application/json"),
            ("Mcp-Session-Id", sid),
            ("MCP-Protocol-Version", "2026-07-28"),
        ],
        body=call_body,
    )
    assert st == 200
    call_json = json.loads(body.decode("utf-8"))
    assert call_json["result"]["structuredContent"]["message"] == "hello-bridge"

    # Subscribe to tasks + emit task event so GET /mcp SSE carries framed events
    sub_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "subscriptions/listen",
            "params": {"includeTasks": True},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    st, hdrs, body = bridge.request(
        "POST",
        "/mcp",
        headers=[
            ("Accept", "application/json, text/event-stream"),
            ("Content-Type", "application/json"),
            ("Mcp-Session-Id", sid),
            ("MCP-Protocol-Version", "2026-07-28"),
        ],
        body=sub_body,
    )
    assert st == 200 and hdrs.get("content-type") == "text/event-stream"
    assert b"notifications/subscriptions/acknowledged" in body

    st, hdrs, body = bridge.request(
        "GET",
        "/mcp",
        headers=[
            ("Accept", "text/event-stream"),
            ("Mcp-Session-Id", sid),
            ("MCP-Protocol-Version", "2026-07-28"),
        ],
    )
    assert st == 200 and hdrs.get("content-type") == "text/event-stream"
    sse_text = body.decode("utf-8")
    assert "id: " in sse_text and "event: message" in sse_text and "data: " in sse_text

    # DELETE /mcp -> 204 -> subsequent POST -> 404
    st_del, _, _ = bridge.request(
        "DELETE",
        "/mcp",
        headers=[("Mcp-Session-Id", sid), ("MCP-Protocol-Version", "2026-07-28")],
    )
    assert st_del == 204

    st_after, _, _ = bridge.request(
        "POST",
        "/mcp",
        headers=[
            ("Accept", "application/json, text/event-stream"),
            ("Content-Type", "application/json"),
            ("Mcp-Session-Id", sid),
            ("MCP-Protocol-Version", "2026-07-28"),
        ],
        body=b'{"jsonrpc":"2.0","id":4,"method":"ping"}',
    )
    assert st_after == 404


def test_exact_1mib_payload_boundary(bridge: LiveBridge) -> None:
    init_body = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}'
    st, hdrs, _ = bridge.request(
        "POST",
        "/mcp",
        headers=[("Accept", "application/json, text/event-stream"), ("Content-Type", "application/json")],
        body=init_body,
    )
    assert st == 200
    sid = hdrs["mcp-session-id"]

    prefix = b'{"jsonrpc":"2.0","id":10,"method":"ping","params":{"pad":"'
    suffix = b'"}}'
    exact_pad = MAX_PAYLOAD_BYTES - len(prefix) - len(suffix)
    exact_1mib = prefix + (b"a" * exact_pad) + suffix
    assert len(exact_1mib) == MAX_PAYLOAD_BYTES

    st_ok, _, body_ok = bridge.request(
        "POST",
        "/mcp",
        headers=[
            ("Accept", "application/json, text/event-stream"),
            ("Content-Type", "application/json"),
            ("Mcp-Session-Id", sid),
            ("MCP-Protocol-Version", "2025-11-25"),
        ],
        body=exact_1mib,
    )
    assert st_ok == 200, f"Exact {MAX_PAYLOAD_BYTES}-byte body expected 200, got {st_ok}: {body_ok!r}"
    assert json.loads(body_ok.decode("utf-8")) == {"jsonrpc": "2.0", "id": 10, "result": {}}

    over_1mib = prefix + (b"a" * (exact_pad + 1)) + suffix
    assert len(over_1mib) == MAX_PAYLOAD_BYTES + 1

    st_413, _, _ = bridge.request(
        "POST",
        "/mcp",
        headers=[
            ("Accept", "application/json, text/event-stream"),
            ("Content-Type", "application/json"),
            ("Mcp-Session-Id", sid),
            ("MCP-Protocol-Version", "2025-11-25"),
        ],
        body=over_1mib,
    )
    assert st_413 == 413, f"{MAX_PAYLOAD_BYTES + 1}-byte body expected 413, got {st_413}"

    st_del, _, _ = bridge.request(
        "DELETE",
        "/mcp",
        headers=[("Mcp-Session-Id", sid), ("MCP-Protocol-Version", "2025-11-25")],
    )
    assert st_del == 204


def test_crash_isolation_and_respawn(bridge: LiveBridge) -> None:
    assert bridge.proc.pid is not None
    child_pids = find_child_worker_pids(bridge.proc.pid)
    assert len(child_pids) == 1, f"Expected 1 child worker PID, found {child_pids}"
    old_child_pid = child_pids[0]

    # Establish an active session before killing worker
    init_body = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}'
    st, hdrs, _ = bridge.request(
        "POST",
        "/mcp",
        headers=[("Accept", "application/json, text/event-stream"), ("Content-Type", "application/json")],
        body=init_body,
    )
    assert st == 200
    pre_crash_sid = hdrs["mcp-session-id"]

    # Send SIGKILL ONLY to the child blood-mcp-http --session worker
    os.kill(old_child_pid, signal.SIGKILL)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if old_child_pid not in find_child_worker_pids(bridge.proc.pid):
            break
        time.sleep(0.05)

    # HTTP bridge server itself MUST still be alive
    assert bridge.proc.poll() is None, "HTTP bridge process exited after child SIGKILL!"

    # Next request on pre-crash session must be handled cleanly (503 on broken pipe/EOF or 404 after transparent respawn)
    st_next, _, _ = bridge.request(
        "POST",
        "/mcp",
        headers=[
            ("Accept", "application/json, text/event-stream"),
            ("Content-Type", "application/json"),
            ("Mcp-Session-Id", pre_crash_sid),
            ("MCP-Protocol-Version", "2025-11-25"),
        ],
        body=b'{"jsonrpc":"2.0","id":2,"method":"ping"}',
    )
    assert st_next in (503, 404), f"Expected 503 or 404 after child SIGKILL, got {st_next}"

    # /healthz must report respawns >= 1 and a new worker PID must be running
    st_hz, _, hz_body = bridge.request("GET", "/healthz")
    assert st_hz == 200
    hz = json.loads(hz_body.decode("utf-8"))
    assert hz.get("ok") is True and hz.get("respawns", 0) >= 1, f"Expected respawns >= 1, got {hz!r}"

    new_child_pids = find_child_worker_pids(bridge.proc.pid)
    assert len(new_child_pids) == 1 and new_child_pids[0] != old_child_pid, (
        f"Expected new child worker PID != {old_child_pid}, got {new_child_pids}"
    )

    # Fresh initialize + tools/call MUST succeed on the respawned worker
    st_init2, hdrs2, _ = bridge.request(
        "POST",
        "/mcp",
        headers=[("Accept", "application/json, text/event-stream"), ("Content-Type", "application/json")],
        body=init_body,
    )
    assert st_init2 == 200
    sid2 = hdrs2["mcp-session-id"]

    call_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "echo_validated", "arguments": {"message": "after-respawn", "count": 3, "mode": "fast"}},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    st_call2, _, body2 = bridge.request(
        "POST",
        "/mcp",
        headers=[
            ("Accept", "application/json, text/event-stream"),
            ("Content-Type", "application/json"),
            ("Mcp-Session-Id", sid2),
            ("MCP-Protocol-Version", "2025-11-25"),
        ],
        body=call_body,
    )
    assert st_call2 == 200
    res2 = json.loads(body2.decode("utf-8"))
    assert res2["result"]["structuredContent"]["message"] == "after-respawn"


def main() -> int:
    if not BIN_PATH.is_file() or not os.access(BIN_PATH, os.X_OK):
        sys.stderr.write(f"Missing executable binary: {BIN_PATH}\n")
        return 2

    test_non_loopback_rejected()
    print("[PASS] non-loopback --host (0.0.0.0 / LAN / hostname) rejected")

    bridge = LiveBridge()
    try:
        test_bridge_endpoints_and_guards(bridge)
        print("[PASS] /healthz, POST /mcp, GET /mcp SSE, DELETE /mcp, invalid Content-Length 400, >1 MiB 413")

        test_exact_1mib_payload_boundary(bridge)
        print("[PASS] exact 1 MiB (1048576-byte) JSON body -> HTTP 200; 1048577-byte JSON body -> HTTP 413")

        test_crash_isolation_and_respawn(bridge)
        print("[PASS] child worker SIGKILL crash isolation, /healthz respawns >= 1, and fresh initialize + tools/call recovery")
    finally:
        rc, stderr = bridge.close()
        assert rc == 0, f"http_bridge exited with {rc}, stderr={stderr!r}"
        # Verify no orphaned child worker remains after bridge shutdown
        if bridge.proc.pid is not None:
            leftover = find_child_worker_pids(bridge.proc.pid)
            assert not leftover, f"Orphaned child worker PIDs left after bridge exit: {leftover}"

    print("\nALL HTTP BRIDGE INTEGRATION & CRASH-ISOLATION TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
