#!/usr/bin/env python3
"""Full MCP Streamable HTTP conformance suite (Python 3.10+ stdlib only, python3 -I).

Tests all required clauses across 2025-03-26, 2025-06-18, 2025-11-25, and 2026-07-28
against BOTH:
  1. Direct `./cli/blood-mcp-http --session` engine
  2. Live loopback `python3 -I host/http_bridge.py --port 0` server
"""

from __future__ import annotations

import http.client
import json
import os
import re
import selectors
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_PATH = REPO_ROOT / "cli" / "blood-mcp-http"
BRIDGE_SCRIPT = REPO_ROOT / "host" / "http_bridge.py"

MAX_PAYLOAD_BYTES = 1_048_576
ACCEPT_POST = "application/json, text/event-stream"
ACCEPT_GET = "text/event-stream"
VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28")
LISTENING_RE = re.compile(r"^listening on http://\[?([^\]:]+)\]?:(\d+)/mcp$")


def _subproc_env() -> dict[str, str]:
    env = os.environ.copy()
    env["BLOOD_TOOLCHAIN_AUTO"] = "0"
    env["BLOOD_OFFLINE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


@dataclass
class HttpOutcome:
    status: int
    headers: dict[str, str]
    headers_multi: list[tuple[str, str]]
    content_type: str
    body: str
    session_id: str | None
    protocol_version: str | None


class SessionRunner:
    """Drives `./cli/blood-mcp-http --session` over bounded NDJSON."""

    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [str(BIN_PATH), "--session"],
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_subproc_env(),
            bufsize=0,
        )
        self._rx = bytearray()
        self.now_ms = 10_000

    def close(self) -> None:
        if self.proc.stdin and not self.proc.stdin.closed:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
                self.proc.wait(timeout=2.0)

    def _readline(self, timeout_sec: float = 10.0) -> bytes:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + timeout_sec
        sel = selectors.DefaultSelector()
        sel.register(fd, selectors.EVENT_READ)
        try:
            while True:
                idx = self._rx.find(b"\n")
                if idx != -1:
                    line = bytes(self._rx[:idx])
                    del self._rx[: idx + 1]
                    return line
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Timed out reading from blood-mcp-http --session")
                if not sel.select(timeout=rem):
                    raise TimeoutError("Timed out reading from blood-mcp-http --session")
                chunk = os.read(fd, 65536)
                if not chunk:
                    stderr = self.proc.stderr.read().decode("utf-8", errors="replace") if self.proc.stderr else ""
                    raise RuntimeError(f"Unexpected EOF from blood-mcp-http --session: {stderr!r}")
                self._rx.extend(chunk)
        finally:
            sel.close()

    def cmd(self, payload: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8") + b"\n"
        self.proc.stdin.write(raw)
        self.proc.stdin.flush()
        line = self._readline()
        return json.loads(line.decode("utf-8"))

    def reset(self) -> None:
        res = self.cmd({"op": "reset"})
        assert res.get("ok") is True, f"reset failed: {res!r}"
        self.now_ms = 10_000

    def request(
        self,
        method: str,
        path: str = "/mcp",
        headers: list[tuple[str, str]] | None = None,
        body: str = "",
        now_ms: int | None = None,
        remote_is_loopback: bool = True,
    ) -> HttpOutcome:
        if headers is None:
            headers = [("Host", "127.0.0.1:8765")]
        hdr_objs = [{"name": k, "value": v} for k, v in headers]
        req = {
            "method": method,
            "path": path,
            "headers": hdr_objs,
            "body": body,
            "now_ms": self.now_ms if now_ms is None else now_ms,
            "remote_is_loopback": remote_is_loopback,
        }
        env = self.cmd({"op": "http", "req": req})
        assert env.get("ok") is True and "response" in env, f"Session op=http failed: {env!r}"
        r = env["response"]
        hdr_list = [(h["name"], h["value"]) for h in r.get("headers", [])]
        hdr_map = {k.lower(): v for k, v in hdr_list}
        return HttpOutcome(
            status=int(r["status"]),
            headers=hdr_map,
            headers_multi=hdr_list,
            content_type=r.get("content_type", ""),
            body=r.get("body", ""),
            session_id=r.get("session_id"),
            protocol_version=r.get("protocol_version"),
        )


class BridgeRunner:
    """Drives live loopback `python3 -I host/http_bridge.py --port 0` over TCP."""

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
            raise RuntimeError(f"http_bridge.py failed to start cleanly: stdout={line!r}, stderr={stderr!r}")
        self.host = m.group(1)
        self.port = int(m.group(2))

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3.0)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
                self.proc.wait(timeout=2.0)

    def raw_request(
        self,
        method: str,
        path: str = "/mcp",
        headers: list[tuple[str, str]] | None = None,
        body_bytes: bytes = b"",
        auto_content_length: bool = True,
    ) -> HttpOutcome:
        if headers is None:
            headers = [("Host", f"127.0.0.1:{self.port}")]
        has_cl = any(k.lower() == "content-length" for k, _ in headers)
        lines = [f"{method} {path} HTTP/1.1"]
        for k, v in headers:
            lines.append(f"{k}: {v}")
        if method == "POST" and auto_content_length and not has_cl:
            lines.append(f"Content-Length: {len(body_bytes)}")
        lines.append("Connection: close")
        req_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body_bytes

        with socket.create_connection((self.host, self.port), timeout=10.0) as sock:
            sock.settimeout(10.0)
            try:
                sock.sendall(req_bytes)
            except OSError:
                # Server may immediately write 413/400 and close before draining >1 MiB body.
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
        raw_resp = b"".join(chunks)
        sep = raw_resp.find(b"\r\n\r\n")
        assert sep != -1, f"Malformed HTTP response: {raw_resp[:200]!r}"
        head_bytes = raw_resp[:sep]
        resp_body_bytes = raw_resp[sep + 4 :]

        head_lines = head_bytes.decode("iso-8859-1").split("\r\n")
        status_parts = head_lines[0].split(" ", 2)
        status = int(status_parts[1])
        hdr_list: list[tuple[str, str]] = []
        hdr_map: dict[str, str] = {}
        for hl in head_lines[1:]:
            if ":" in hl:
                k, v = hl.split(":", 1)
                hdr_list.append((k.strip(), v.strip()))
                hdr_map[k.strip().lower()] = v.strip()

        return HttpOutcome(
            status=status,
            headers=hdr_map,
            headers_multi=hdr_list,
            content_type=hdr_map.get("content-type", ""),
            body=resp_body_bytes.decode("utf-8", errors="replace"),
            session_id=hdr_map.get("mcp-session-id"),
            protocol_version=hdr_map.get("mcp-protocol-version"),
        )

    def request(
        self,
        method: str,
        path: str = "/mcp",
        headers: list[tuple[str, str]] | None = None,
        body: str = "",
        now_ms: int | None = None,
    ) -> HttpOutcome:
        del now_ms
        return self.raw_request(method, path, headers, body.encode("utf-8"), auto_content_length=True)


def parse_sse_frames(body: str) -> list[dict[str, str]]:
    """Parse SSE event stream body into list of {id, event, data} dicts."""
    frames: list[dict[str, str]] = []
    blocks = [b for b in body.split("\n\n") if b.strip()]
    for blk in blocks:
        ev: dict[str, Any] = {"id": "", "event": "", "data_lines": []}
        for line in blk.split("\n"):
            if line.startswith("id: "):
                ev["id"] = line[4:]
            elif line.startswith("event: "):
                ev["event"] = line[7:]
            elif line.startswith("data: "):
                ev["data_lines"].append(line[6:])
            elif line == "data:":
                ev["data_lines"].append("")
        frames.append({"id": ev["id"], "event": ev["event"], "data": "\n".join(ev["data_lines"])})
    return frames


def default_host_for(runner: SessionRunner | BridgeRunner) -> str:
    if isinstance(runner, BridgeRunner):
        return f"127.0.0.1:{runner.port}"
    return "127.0.0.1:8765"


def make_headers(
    runner: SessionRunner | BridgeRunner,
    *,
    host: str | None = None,
    origin: str | None = None,
    accept: str | None = ACCEPT_POST,
    content_type: str | None = "application/json",
    session_id: str | None = None,
    protocol_version: str | None = None,
    last_event_id: str | None = None,
    extra: list[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    hdrs: list[tuple[str, str]] = []
    if host is not None:
        hdrs.append(("Host", host))
    else:
        hdrs.append(("Host", default_host_for(runner)))
    if origin is not None:
        hdrs.append(("Origin", origin))
    if accept is not None:
        hdrs.append(("Accept", accept))
    if content_type is not None:
        hdrs.append(("Content-Type", content_type))
    if session_id is not None:
        hdrs.append(("Mcp-Session-Id", session_id))
    if protocol_version is not None:
        hdrs.append(("MCP-Protocol-Version", protocol_version))
    if last_event_id is not None:
        hdrs.append(("Last-Event-ID", last_event_id))
    if extra:
        hdrs.extend(extra)
    return hdrs


def init_session(
    runner: SessionRunner | BridgeRunner,
    version: str,
    *,
    req_id: int = 1,
    origin: str | None = None,
) -> tuple[str, dict[str, Any], HttpOutcome]:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "initialize",
            "params": {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": {"name": "conformance-suite", "version": "1.0.0"},
            },
        },
        separators=(",", ":"),
    )
    resp = runner.request(
        "POST",
        "/mcp",
        headers=make_headers(runner, origin=origin),
        body=body,
    )
    assert resp.status == 200, f"initialize({version}) expected 200, got {resp.status}: {resp.body}"
    assert resp.session_id, f"initialize({version}) missing Mcp-Session-Id"
    parsed = json.loads(resp.body)
    return resp.session_id, parsed, resp


def rpc_post(
    runner: SessionRunner | BridgeRunner,
    sid: str,
    version_hdr: str | None,
    payload: Any,
    *,
    now_ms: int | None = None,
) -> HttpOutcome:
    body = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    return runner.request(
        "POST",
        "/mcp",
        headers=make_headers(runner, session_id=sid, protocol_version=version_hdr),
        body=body,
        now_ms=now_ms,
    )


def run_suite_for_target(target_name: str, runner: SessionRunner | BridgeRunner) -> list[tuple[str, bool, str]]:
    results: list[tuple[str, bool, str]] = []

    def check(clause: str, fn: Any) -> None:
        try:
            detail = fn()
            results.append((f"[{target_name}] {clause}", True, detail or "ok"))
        except AssertionError as exc:
            results.append((f"[{target_name}] {clause}", False, str(exc)))
        except Exception as exc:
            results.append((f"[{target_name}] {clause}", False, f"unexpected {type(exc).__name__}: {exc}"))

    ping_body = '{"jsonrpc":"2.0","id":1,"method":"ping"}'

    # 1. Host validation (403 on missing/bad host, @ userinfo, invalid port, mismatch, duplicate)
    def clause_host_validation() -> str:
        bad_hosts: list[list[tuple[str, str]]] = [
            [("Accept", ACCEPT_POST), ("Content-Type", "application/json")],  # missing Host
            [("Host", "evil.example:8765"), ("Accept", ACCEPT_POST), ("Content-Type", "application/json")],
            [("Host", "user@127.0.0.1:8765"), ("Accept", ACCEPT_POST), ("Content-Type", "application/json")],
            [("Host", "127.0.0.1:abc"), ("Accept", ACCEPT_POST), ("Content-Type", "application/json")],
            [("Host", "127.0.0.1:0"), ("Accept", ACCEPT_POST), ("Content-Type", "application/json")],
            [("Host", "127.0.0.1:70000"), ("Accept", ACCEPT_POST), ("Content-Type", "application/json")],
            [("Host", "[::1"), ("Accept", ACCEPT_POST), ("Content-Type", "application/json")],
            [
                ("Host", "127.0.0.1:8765"),
                ("Host", "localhost:8765"),
                ("Accept", ACCEPT_POST),
                ("Content-Type", "application/json"),
            ],
        ]
        for idx, hdrs in enumerate(bad_hosts):
            r = runner.request("POST", "/mcp", headers=hdrs, body=ping_body)
            assert r.status == 403, f"bad host case #{idx} ({hdrs[0] if hdrs else 'missing'}) returned {r.status} ({r.body})"
        # Valid Host variants: localhost, [::1]
        for ok_host in ("localhost:8765", "[::1]:8765"):
            r = runner.request(
                "POST",
                "/mcp",
                headers=make_headers(runner, host=ok_host),
                body='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}',
            )
            assert r.status == 200, f"valid host {ok_host} failed with {r.status}: {r.body}"
            assert r.session_id
            runner.request("DELETE", "/mcp", headers=make_headers(runner, host=ok_host, accept=None, content_type=None, session_id=r.session_id, protocol_version="2025-11-25"))
        return f"verified {len(bad_hosts)} invalid Hosts -> 403 and valid loopback Hosts -> 200"

    check("host_validation_403", clause_host_validation)

    # 2. Origin validation (403 on evil/null/rebinding, 200 on loopback or omitted)
    def clause_origin_validation() -> str:
        bad_origins = [
            "https://evil.example",
            "null",
            "",
            "http://127.0.0.1.evil.com",
            "http://user@127.0.0.1:8765",
            "http://127.0.0.1/evil",
            "ftp://127.0.0.1",
            "http://[::1:8765",
        ]
        for org in bad_origins:
            r = runner.request("POST", "/mcp", headers=make_headers(runner, origin=org), body=ping_body)
            assert r.status == 403, f"origin {org!r} returned {r.status} instead of 403 ({r.body})"

        ok_origins = [None, "http://127.0.0.1", "http://127.0.0.1:8765", "http://localhost:3000", "http://[::1]:8765"]
        for org in ok_origins:
            sid, _, _ = init_session(runner, "2025-11-25", origin=org)
            runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid, protocol_version="2025-11-25"))
        return f"verified {len(bad_origins)} forbidden Origins -> 403 and {len(ok_origins)} allowed Origins -> 200"

    check("origin_csrf_dns_rebinding_403", clause_origin_validation)

    # 3. Accept / Content-Type / 405 / 404 / 413 / 429+Retry-After
    def clause_http_status_guards() -> str:
        # 406 Accept
        for bad_acc in (
            None,
            "application/json",
            "text/event-stream",
            "*/*",
            "application/json;q=0, text/event-stream",
            "application/json, text/event-stream;q=0.0",
        ):
            r = runner.request("POST", "/mcp", headers=make_headers(runner, accept=bad_acc), body=ping_body)
            assert r.status == 406, f"POST Accept={bad_acc!r} returned {r.status} instead of 406"
        r_get_406 = runner.request("GET", "/mcp", headers=make_headers(runner, accept="application/json", content_type=None))
        assert r_get_406.status == 406, f"GET Accept=application/json returned {r_get_406.status}"

        # 415 Content-Type
        for bad_ct in (None, "text/plain", "application/xml", "application/json; charset=latin-1"):
            r = runner.request("POST", "/mcp", headers=make_headers(runner, content_type=bad_ct), body=ping_body)
            assert r.status == 415, f"Content-Type={bad_ct!r} returned {r.status} instead of 415"
        # charset=utf-8 allowed
        sid_ct, _, _ = init_session(runner, "2025-11-25")
        r_ct_ok = runner.request(
            "POST",
            "/mcp",
            headers=make_headers(runner, content_type="application/json; charset=utf-8", session_id=sid_ct, protocol_version="2025-11-25"),
            body=ping_body,
        )
        assert r_ct_ok.status == 200, f"application/json; charset=utf-8 returned {r_ct_ok.status}"
        runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid_ct, protocol_version="2025-11-25"))

        # 405 Method Not Allowed + Allow header
        for meth in ("PUT", "PATCH", "OPTIONS"):
            r_405 = runner.request(meth, "/mcp", headers=make_headers(runner, accept=None, content_type=None))
            assert r_405.status == 405, f"{meth} /mcp returned {r_405.status}"
            assert "allow" in r_405.headers, f"{meth} /mcp missing Allow header: {r_405.headers}"

        # 404 on /other and unknown session
        r_other = runner.request("GET", "/other", headers=make_headers(runner, accept=ACCEPT_GET, content_type=None))
        assert r_other.status == 404, f"GET /other returned {r_other.status}"
        r_unk_sess = runner.request(
            "POST",
            "/mcp",
            headers=make_headers(runner, session_id="nonexistent-session", protocol_version="2025-11-25"),
            body=ping_body,
        )
        assert r_unk_sess.status == 404, f"unknown session returned {r_unk_sess.status}"

        # 413 Payload Too Large (>1 MiB)
        if isinstance(runner, BridgeRunner):
            big_body = b'{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + (b"a" * (MAX_PAYLOAD_BYTES + 64)) + b'"}'
            r_413 = runner.raw_request("POST", "/mcp", headers=make_headers(runner), body_bytes=big_body)
            assert r_413.status == 413, f"bridge >1 MiB returned {r_413.status}"
        else:
            r_413 = runner.request(
                "POST",
                "/mcp",
                headers=make_headers(runner, extra=[("Content-Length", str(MAX_PAYLOAD_BYTES + 1))]),
                body=ping_body,
            )
            assert r_413.status == 413, f"session >1 MiB Content-Length returned {r_413.status}"

        # 429 + Retry-After on rate limit exhaustion
        sid_rl, _, _ = init_session(runner, "2025-11-25")
        saw_429 = False
        for i in range(65):
            r_rl = rpc_post(
                runner,
                sid_rl,
                "2025-11-25",
                {"jsonrpc": "2.0", "id": 100 + i, "method": "ping"},
                now_ms=runner.now_ms if isinstance(runner, SessionRunner) else None,
            )
            if r_rl.status == 429:
                assert "retry-after" in r_rl.headers, f"429 missing Retry-After: {r_rl.headers}"
                assert int(r_rl.headers["retry-after"]) >= 1
                saw_429 = True
                break
            assert r_rl.status == 200, f"unexpected status during rate limit loop: {r_rl.status}"
        assert saw_429, "did not trigger 429 within 65 requests"
        if isinstance(runner, SessionRunner):
            # Advance past 10s window and verify recovery
            r_rec = rpc_post(runner, sid_rl, "2025-11-25", {"jsonrpc": "2.0", "id": 999, "method": "ping"}, now_ms=runner.now_ms + 11_000)
            assert r_rec.status == 200, f"rate limit did not recover after window: {r_rec.status}"
        runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid_rl, protocol_version="2025-11-25"))
        return "verified 406, 415, 405+Allow, 404, 413, and 429+Retry-After"

    check("http_status_guards_406_415_405_404_413_429", clause_http_status_guards)

    # 4. Version negotiation & MCP-Protocol-Version + batching across all 4 versions
    def clause_version_matrix_and_batching() -> str:
        # Unrecognized version negotiates fallback 2025-11-25
        sid_fb, init_fb, _ = init_session(runner, "2099-01-01")
        assert init_fb["result"]["protocolVersion"] == "2025-11-25", f"bad fallback: {init_fb}"
        runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid_fb, protocol_version="2025-11-25"))

        for ver in VERSIONS:
            sid, init_obj, init_http = init_session(runner, ver)
            assert init_obj["result"]["protocolVersion"] == ver, f"negotiated mismatch for {ver}: {init_obj}"
            assert init_http.protocol_version == ver
            assert init_obj["result"]["serverInfo"]["version"] == json.loads(
                (REPO_ROOT / "manifest.json").read_text()
            )["version"]

            # Unknown or mismatched MCP-Protocol-Version -> 400
            r_unk_v = rpc_post(runner, sid, "1999-01-01", {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            assert r_unk_v.status == 400, f"unknown version header for {ver} returned {r_unk_v.status}"

            other_ver = "2025-06-18" if ver != "2025-06-18" else "2025-11-25"
            r_mis_v = rpc_post(runner, sid, other_ver, {"jsonrpc": "2.0", "id": 3, "method": "ping"})
            assert r_mis_v.status == 400, f"mismatched version header for {ver} returned {r_mis_v.status}"

            # Missing MCP-Protocol-Version header
            r_omit_v = rpc_post(runner, sid, None, {"jsonrpc": "2.0", "id": 4, "method": "ping"})
            if ver == "2025-03-26":
                assert r_omit_v.status == 200, f"2025-03-26 should allow omitted header, got {r_omit_v.status}"
            else:
                assert r_omit_v.status == 400, f"{ver} must reject omitted MCP-Protocol-Version with 400, got {r_omit_v.status}"

            # Batch payload test
            batch_payload = [
                {"jsonrpc": "2.0", "id": 5, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            ]
            r_batch = rpc_post(runner, sid, ver, batch_payload)
            if ver == "2025-03-26":
                assert r_batch.status == 200, f"2025-03-26 batch should succeed, got {r_batch.status}: {r_batch.body}"
                arr = json.loads(r_batch.body)
                assert isinstance(arr, list) and len(arr) == 1 and arr[0]["id"] == 5
                # Notification-only batch -> 202
                r_batch_notif = rpc_post(runner, sid, ver, [{"jsonrpc": "2.0", "method": "notifications/initialized"}])
                assert r_batch_notif.status == 202, f"2025-03-26 notif-only batch expected 202, got {r_batch_notif.status}"
                # Empty batch -> 400/-32600
                r_batch_empty = rpc_post(runner, sid, ver, [])
                assert r_batch_empty.status == 400 and json.loads(r_batch_empty.body)["error"]["code"] == -32600
            else:
                assert r_batch.status == 400, f"{ver} must reject batch with 400, got {r_batch.status}"
                assert json.loads(r_batch.body)["error"]["code"] == -32600

            runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid, protocol_version=ver))
        # On stateless requests, distinguish bad arguments from invalid
        # protocol envelopes. Whitespace in a name header cannot rescue a
        # mismatched name, or make an invalid argument valid.
        def stateless_call(name: str, args: Any, header: str) -> dict[str, Any]:
            params = {
                "name": name,
                "arguments": args,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            }
            resp = runner.request(
                "POST",
                headers=make_headers(
                    runner,
                    protocol_version="2026-07-28",
                    extra=[("Mcp-Method", "tools/call"), ("Mcp-Name", header)],
                ),
                body=json.dumps({"jsonrpc": "2.0", "id": "r-4", "method": "tools/call", "params": params}),
            )
            obj = json.loads(resp.body)
            assert obj["id"] == "r-4"
            assert resp.status == (400 if header.strip() != name else 200)
            return obj

        name = "echo_validated"
        padded = f" \t{name}\t "
        good = {"message": 'hello "world"', "count": 1, "mode": "safe"}
        result = stateless_call(name, good, padded)["result"]
        assert result["resultType"] == "complete" and result["isError"] is False
        assert json.loads(result["content"][0]["text"]) == good
        assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["version"] == json.loads(
            (REPO_ROOT / "manifest.json").read_text()
        )["version"]
        for args, path in (({}, "/message"), ({**good, "count": 0}, "/count")):
            result = stateless_call(name, args, padded)["result"]
            assert result["resultType"] == "complete" and result["isError"] is True
            assert path in result["content"][0]["text"]
        assert stateless_call(name, [], padded)["error"]["code"] == -32602
        assert stateless_call("unknown", {}, "unknown")["error"]["code"] == -32602
        assert stateless_call(name, good, "other")["error"]["code"] == -32020
        return "verified negotiation, version headers, batching, and stateless tool error handling"

    check("protocol_version_negotiation_and_batching", clause_version_matrix_and_batching)

    # 5. Mcp-Session-Id lifecycle (initialize -> active -> DELETE 204 -> subsequent POST/GET/DELETE 404)
    def clause_session_lifecycle() -> str:
        sid, _, _ = init_session(runner, "2025-11-25")
        r_ping = rpc_post(runner, sid, "2025-11-25", {"jsonrpc": "2.0", "id": 10, "method": "ping"})
        assert r_ping.status == 200

        r_del = runner.request(
            "DELETE",
            "/mcp",
            headers=make_headers(runner, accept=None, content_type=None, session_id=sid, protocol_version="2025-11-25"),
        )
        assert r_del.status == 204, f"DELETE /mcp expected 204, got {r_del.status}"

        r_post_after = rpc_post(runner, sid, "2025-11-25", {"jsonrpc": "2.0", "id": 11, "method": "ping"})
        assert r_post_after.status == 404, f"POST after DELETE expected 404, got {r_post_after.status}"

        r_get_after = runner.request(
            "GET",
            "/mcp",
            headers=make_headers(runner, accept=ACCEPT_GET, content_type=None, session_id=sid, protocol_version="2025-11-25"),
        )
        assert r_get_after.status == 404, f"GET after DELETE expected 404, got {r_get_after.status}"

        r_del_after = runner.request(
            "DELETE",
            "/mcp",
            headers=make_headers(runner, accept=None, content_type=None, session_id=sid, protocol_version="2025-11-25"),
        )
        assert r_del_after.status == 404, f"second DELETE expected 404, got {r_del_after.status}"
        return "verified Mcp-Session-Id initialize -> active -> DELETE 204 -> POST/GET/DELETE 404"

    check("session_lifecycle_delete_204_and_404", clause_session_lifecycle)

    # 6. 2026-07-28 subscriptions/listen + SSE framing + Last-Event-ID replay + unsubscribe
    def clause_subscriptions_sse_and_replay() -> str:
        sid, init_obj, _ = init_session(runner, "2026-07-28")
        assert "io.modelcontextprotocol/subscriptions" in init_obj["result"]["capabilities"]["extensions"]

        r_sub = rpc_post(
            runner,
            sid,
            "2026-07-28",
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "subscriptions/listen",
                "params": {
                    "toolsListChanged": True,
                    "promptsListChanged": False,
                    "resourcesListChanged": False,
                    "resourceSubscriptions": ["mem://demo/a"],
                    "includeTasks": True,
                },
            },
        )
        assert r_sub.status == 200 and r_sub.content_type == "text/event-stream", f"bad sub response: {r_sub.status} {r_sub.content_type}"
        frames = parse_sse_frames(r_sub.body)
        assert len(frames) == 2, f"expected 2 SSE frames, got {len(frames)}: {r_sub.body!r}"
        assert frames[0]["id"] and frames[0]["event"] == "message"
        resp_data = json.loads(frames[0]["data"])
        sub_id = resp_data["result"]["_meta"]["io.modelcontextprotocol/subscriptionId"]
        assert isinstance(sub_id, str) and sub_id
        ack_data = json.loads(frames[1]["data"])
        assert ack_data["method"] == "notifications/subscriptions/acknowledged"
        assert ack_data["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"] == sub_id

        # Trigger filtered notifications (both SessionRunner via op=notify and BridgeRunner via approval_task!)
        if isinstance(runner, SessionRunner):
            n1 = runner.cmd({"op": "notify", "session_id": sid, "method": "notifications/tools/list_changed", "params_json": "{}", "resource_uri": None})
            assert n1["queued"] == 1
            n2 = runner.cmd({"op": "notify", "session_id": sid, "method": "notifications/prompts/list_changed", "params_json": "{}", "resource_uri": None})
            assert n2["queued"] == 0
            n3 = runner.cmd({"op": "notify", "session_id": sid, "method": "notifications/resources/updated", "params_json": '{"uri":"mem://demo/a"}', "resource_uri": "mem://demo/a"})
            assert n3["queued"] == 1
            n4 = runner.cmd({"op": "notify", "session_id": sid, "method": "notifications/resources/updated", "params_json": '{"uri":"mem://demo/b"}', "resource_uri": "mem://demo/b"})
            assert n4["queued"] == 0

        # Emit a task event (works on both SessionRunner and BridgeRunner because includeTasks=True)
        r_tc = rpc_post(
            runner,
            sid,
            "2026-07-28",
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {
                    "name": "approval_task",
                    "arguments": {"action": "sse-test"},
                    "_meta": {"io.modelcontextprotocol/tasks": {"ttl": 5000}},
                },
            },
        )
        assert r_tc.status == 200

        # GET /mcp without Last-Event-ID returns all events
        r_get_all = runner.request(
            "GET",
            "/mcp",
            headers=make_headers(runner, accept=ACCEPT_GET, content_type=None, session_id=sid, protocol_version="2026-07-28"),
        )
        assert r_get_all.status == 200 and r_get_all.content_type == "text/event-stream"
        all_frames = parse_sse_frames(r_get_all.body)
        expected_min = 5 if isinstance(runner, SessionRunner) else 3
        assert len(all_frames) >= expected_min, f"expected >={expected_min} SSE events, got {len(all_frames)}"
        assert any("notifications/tasks" in f["data"] for f in all_frames)

        # GET /mcp with Last-Event-ID == frames[1]["id"] replays strictly subsequent events
        r_replay = runner.request(
            "GET",
            "/mcp",
            headers=make_headers(
                runner,
                accept=ACCEPT_GET,
                content_type=None,
                session_id=sid,
                protocol_version="2026-07-28",
                last_event_id=frames[1]["id"],
            ),
        )
        assert r_replay.status == 200
        replay_frames = parse_sse_frames(r_replay.body)
        assert len(replay_frames) == len(all_frames) - 2, f"replay count mismatch: {len(replay_frames)} vs {len(all_frames)}"
        assert all(f["id"] not in (frames[0]["id"], frames[1]["id"]) for f in replay_frames)

        # Invalid & foreign Last-Event-ID -> 400
        for bad_lid in ("", "not-a-valid-id", "mcp-sess-999999-1"):
            r_bad_lid = runner.request(
                "GET",
                "/mcp",
                headers=make_headers(
                    runner,
                    accept=ACCEPT_GET,
                    content_type=None,
                    session_id=sid,
                    protocol_version="2026-07-28",
                    last_event_id=bad_lid,
                ),
            )
            assert r_bad_lid.status == 400, f"bad Last-Event-ID {bad_lid!r} returned {r_bad_lid.status}"

        # subscriptions/unsubscribe
        r_unsub = rpc_post(runner, sid, "2026-07-28", {"jsonrpc": "2.0", "id": 22, "method": "subscriptions/unsubscribe", "params": {"subscriptionId": sub_id}})
        assert r_unsub.status == 200 and json.loads(r_unsub.body)["result"]["unsubscribed"] is True
        if isinstance(runner, SessionRunner):
            n_after = runner.cmd({"op": "notify", "session_id": sid, "method": "notifications/tools/list_changed", "params_json": "{}", "resource_uri": None})
            assert n_after["queued"] == 0, f"expected 0 queued after unsubscribe, got {n_after}"

        runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid, protocol_version="2026-07-28"))
        return "verified subscriptions/listen, SSE framing, filtered notifications, Last-Event-ID replay, and unsubscribe"

    check("subscriptions_sse_and_last_event_id_replay", clause_subscriptions_sse_and_replay)

    # 7. Tasks, input_required multi-round-trip, tasks/result version split, isolation, task_support
    def clause_tasks_and_input_required() -> str:
        # 7a. 2025-11-25 full task lifecycle + tasks/result allowed
        sid_25, _, _ = init_session(runner, "2025-11-25")

        # task_support enforcement: echo_validated forbids task, approval_task requires task
        r_forbid = rpc_post(
            runner,
            sid_25,
            "2025-11-25",
            {
                "jsonrpc": "2.0",
                "id": 30,
                "method": "tools/call",
                "params": {"name": "echo_validated", "arguments": {"message": "hi", "count": 1, "mode": "fast"}, "task": {"ttl": 1000}},
            },
        )
        assert json.loads(r_forbid.body)["error"]["code"] == -32602

        r_req = rpc_post(
            runner,
            sid_25,
            "2025-11-25",
            {
                "jsonrpc": "2.0",
                "id": 31,
                "method": "tools/call",
                "params": {"name": "approval_task", "arguments": {"action": "deploy"}},
            },
        )
        assert json.loads(r_req.body)["error"]["code"] == -32602

        # Create approval_task -> input_required
        r_create = rpc_post(
            runner,
            sid_25,
            "2025-11-25",
            {
                "jsonrpc": "2.0",
                "id": 32,
                "method": "tools/call",
                "params": {"name": "approval_task", "arguments": {"action": "deploy-prod"}, "task": {"ttl": 5000}},
            },
        )
        task_obj = json.loads(r_create.body)["result"]["task"]
        tid = task_obj["taskId"]
        assert task_obj["status"] == "input_required", f"expected input_required, got {task_obj}"

        # tasks/get and tasks/list
        r_get = rpc_post(runner, sid_25, "2025-11-25", {"jsonrpc": "2.0", "id": 33, "method": "tasks/get", "params": {"taskId": tid}})
        assert json.loads(r_get.body)["result"]["status"] == "input_required"
        r_list = rpc_post(runner, sid_25, "2025-11-25", {"jsonrpc": "2.0", "id": 34, "method": "tasks/list"})
        assert any(t["taskId"] == tid for t in json.loads(r_list.body)["result"]["tasks"])

        # tasks/update invalid input rejected -> stays input_required
        r_upd_bad = rpc_post(
            runner,
            sid_25,
            "2025-11-25",
            {"jsonrpc": "2.0", "id": 35, "method": "tasks/update", "params": {"taskId": tid, "input": {"approved": True, "reason": "no"}}},
        )
        assert json.loads(r_upd_bad.body)["error"]["code"] == -32602

        # tasks/update valid input -> completed
        r_upd_ok = rpc_post(
            runner,
            sid_25,
            "2025-11-25",
            {"jsonrpc": "2.0", "id": 36, "method": "tasks/update", "params": {"taskId": tid, "input": {"approved": True, "reason": "verified"}}},
        )
        assert json.loads(r_upd_ok.body)["result"]["status"] == "completed"

        # tasks/result allowed in 2025-11-25
        r_res_25 = rpc_post(runner, sid_25, "2025-11-25", {"jsonrpc": "2.0", "id": 37, "method": "tasks/result", "params": {"taskId": tid}})
        res_25 = json.loads(r_res_25.body)
        assert "result" in res_25 and res_25["result"]["structuredContent"]["approved"] is True, f"2025-11-25 tasks/result failed: {res_25}"

        # Illegal transitions from terminal completed -> -32602
        r_cancel_term = rpc_post(runner, sid_25, "2025-11-25", {"jsonrpc": "2.0", "id": 38, "method": "tasks/cancel", "params": {"taskId": tid}})
        assert json.loads(r_cancel_term.body)["error"]["code"] == -32602

        # Cross-session task isolation
        sid_other, _, _ = init_session(runner, "2025-11-25")
        for mid, meth, extra_p in (
            (39, "tasks/get", {"taskId": tid}),
            (40, "tasks/cancel", {"taskId": tid}),
            (41, "tasks/update", {"taskId": tid, "input": {"approved": True, "reason": "hijack"}}),
            (42, "tasks/result", {"taskId": tid}),
        ):
            r_iso = rpc_post(runner, sid_other, "2025-11-25", {"jsonrpc": "2.0", "id": mid, "method": meth, "params": extra_p})
            assert json.loads(r_iso.body)["error"]["code"] == -32602, f"cross-session {meth} not isolated: {r_iso.body}"

        # tasks/cancel on active task
        r_create2 = rpc_post(
            runner,
            sid_other,
            "2025-11-25",
            {"jsonrpc": "2.0", "id": 43, "method": "tools/call", "params": {"name": "approval_task", "arguments": {"action": "cancel-me"}, "task": {"ttl": 5000}}},
        )
        tid2 = json.loads(r_create2.body)["result"]["task"]["taskId"]
        r_can = rpc_post(runner, sid_other, "2025-11-25", {"jsonrpc": "2.0", "id": 44, "method": "tasks/cancel", "params": {"taskId": tid2}})
        assert json.loads(r_can.body)["result"]["status"] == "cancelled"
        r_can2 = rpc_post(runner, sid_other, "2025-11-25", {"jsonrpc": "2.0", "id": 45, "method": "tasks/cancel", "params": {"taskId": tid2}})
        assert json.loads(r_can2.body)["error"]["code"] == -32602

        runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid_25, protocol_version="2025-11-25"))
        runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid_other, protocol_version="2025-11-25"))

        # 7b. 2026-07-28: io.modelcontextprotocol/tasks + tasks/result rejected (-32601)
        sid_26, _, _ = init_session(runner, "2026-07-28")
        r_create_26 = rpc_post(
            runner,
            sid_26,
            "2026-07-28",
            {
                "jsonrpc": "2.0",
                "id": 50,
                "method": "tools/call",
                "params": {"name": "approval_task", "arguments": {"action": "v26"}, "_meta": {"io.modelcontextprotocol/tasks": {"ttl": 5000}}},
            },
        )
        tid_26 = json.loads(r_create_26.body)["result"]["task"]["taskId"]
        r_upd_26 = rpc_post(
            runner,
            sid_26,
            "2026-07-28",
            {"jsonrpc": "2.0", "id": 51, "method": "tasks/update", "params": {"taskId": tid_26, "input": {"approved": True, "reason": "ok-26"}}},
        )
        assert json.loads(r_upd_26.body)["result"]["status"] == "completed"
        r_res_26 = rpc_post(runner, sid_26, "2026-07-28", {"jsonrpc": "2.0", "id": 52, "method": "tasks/result", "params": {"taskId": tid_26}})
        assert json.loads(r_res_26.body)["error"]["code"] == -32601, f"2026-07-28 tasks/result should be -32601, got {r_res_26.body}"

        runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid_26, protocol_version="2026-07-28"))
        return "verified tasks/input_required/cancel/isolation/task_support and 2025-11-25 vs 2026-07-28 tasks/result"

    check("tasks_input_required_and_isolation", clause_tasks_and_input_required)

    # 8. JSON Schema subset via echo_validated (type, required, properties, additionalProperties, enum, minLength/maxLength UTF-8 scalars, minimum/maximum, items, integer vs float/bool)
    def clause_json_schema_subset() -> str:
        sid, _, _ = init_session(runner, "2025-11-25")

        # Valid including 4-byte UTF-8 scalar (1 scalar = "😀", minLength 1, maxLength 256)
        r_ok = rpc_post(
            runner,
            sid,
            "2025-11-25",
            {
                "jsonrpc": "2.0",
                "id": 60,
                "method": "tools/call",
                "params": {"name": "echo_validated", "arguments": {"message": "😀", "count": 42, "mode": "safe", "tags": ["alpha", "beta"]}},
            },
        )
        assert r_ok.status == 200 and "result" in json.loads(r_ok.body)

        # Boundary: 256 4-byte emoji scalars (1024 UTF-8 bytes, 256 Unicode scalars) -> MUST pass maxLength: 256
        r_utf8_ok = rpc_post(
            runner,
            sid,
            "2025-11-25",
            {
                "jsonrpc": "2.0",
                "id": 61,
                "method": "tools/call",
                "params": {"name": "echo_validated", "arguments": {"message": "😀" * 256, "count": 1, "mode": "fast"}},
            },
        )
        assert "result" in json.loads(r_utf8_ok.body), f"256 Unicode scalars rejected: {r_utf8_ok.body}"

        bad_args_cases: list[tuple[str, dict[str, Any]]] = [
            ("missing_required", {"message": "hi", "count": 1}),
            ("additional_properties", {"message": "hi", "count": 1, "mode": "fast", "extra": 1}),
            ("enum_mismatch", {"message": "hi", "count": 1, "mode": "turbo"}),
            ("minLength", {"message": "", "count": 1, "mode": "fast"}),
            ("maxLength_scalars", {"message": "😀" * 257, "count": 1, "mode": "fast"}),
            ("minimum", {"message": "hi", "count": 0, "mode": "fast"}),
            ("maximum", {"message": "hi", "count": 101, "mode": "fast"}),
            ("integer_rejects_float", {"message": "hi", "count": 1.5, "mode": "fast"}),
            ("integer_rejects_bool", {"message": "hi", "count": True, "mode": "fast"}),
            ("items_violation", {"message": "hi", "count": 1, "mode": "fast", "tags": ["ok", ""]}),
        ]
        for label, args in bad_args_cases:
            r_bad = rpc_post(
                runner,
                sid,
                "2025-11-25",
                {"jsonrpc": "2.0", "id": 70, "method": "tools/call", "params": {"name": "echo_validated", "arguments": args}},
            )
            parsed = json.loads(r_bad.body)
            assert "error" in parsed and parsed["error"]["code"] == -32602, f"schema case {label} not rejected: {r_bad.body}"

        runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid, protocol_version="2025-11-25"))
        return f"verified UTF-8 scalar lengths and {len(bad_args_cases)} JSON Schema rejection rules"

    check("json_schema_subset_validation", clause_json_schema_subset)

    # 9. Duplicate keys (including \uXXXX escape), NaN/Infinity, & 202 Accepted on notifications
    def clause_strict_json_and_202() -> str:
        sid, _, _ = init_session(runner, "2025-11-25")

        bad_json_bodies = [
            '{"jsonrpc":"2.0","id":1,"id":2,"method":"ping"}',
            '{"jsonrpc":"2.0","\\u0069d":1,"id":2,"method":"ping"}',
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"\\u0061":1,"a":2}}',
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}',
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":Infinity}}',
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":-Infinity}}',
            '{"jsonrpc":"2.0","id":1,"method":"ping"} trailing',
        ]
        for raw_body in bad_json_bodies:
            r_bad = rpc_post(runner, sid, "2025-11-25", raw_body)
            assert r_bad.status == 400, f"bad JSON {raw_body!r} returned {r_bad.status}"
            assert json.loads(r_bad.body)["error"]["code"] == -32700, f"expected -32700 for {raw_body!r}, got {r_bad.body}"

        r_notif = rpc_post(runner, sid, "2025-11-25", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert r_notif.status == 202 and r_notif.body == "", f"notification expected 202 empty body, got {r_notif.status} {r_notif.body!r}"

        runner.request("DELETE", "/mcp", headers=make_headers(runner, accept=None, content_type=None, session_id=sid, protocol_version="2025-11-25"))
        return f"verified {len(bad_json_bodies)} strict JSON -32700 rejections and 202 Accepted on notification"

    check("strict_json_dup_key_nan_and_202", clause_strict_json_and_202)

    return results


def main() -> int:
    if not BIN_PATH.is_file() or not os.access(BIN_PATH, os.X_OK):
        sys.stderr.write(f"Missing executable binary: {BIN_PATH}\n")
        return 2

    all_results: list[tuple[str, bool, str]] = []

    sess = SessionRunner()
    try:
        all_results.extend(run_suite_for_target("session", sess))
    finally:
        sess.close()

    bridge = BridgeRunner()
    try:
        all_results.extend(run_suite_for_target("http_bridge", bridge))
    finally:
        bridge.close()

    passed = 0
    failed = 0
    for name, ok, detail in all_results:
        tag = "PASS" if ok else "FAIL"
        print(f"[{tag}] {name}: {detail}")
        if ok:
            passed += 1
        else:
            failed += 1

    print(f"\nCONFORMANCE SUMMARY: {passed}/{len(all_results)} clauses passed, {failed} failed.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
