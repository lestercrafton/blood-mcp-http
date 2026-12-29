#!/usr/bin/env python3
"""Run 3 fresh interleaved trials of 500-request MCP Streamable HTTP benchmarks.

Compares all 9 runners:
  - blood_session, blood_oneshot, blood_http_bridge
  - python_session, python_oneshot, python_http
  - node_session, node_oneshot, node_http
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
import platform
import re
import selectors
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_PATH = REPO_ROOT / "bench" / "fixtures" / "requests_500.jsonl"
RESULTS_DIR = REPO_ROOT / "bench" / "results"
BLOOD_BIN = REPO_ROOT / "cli" / "blood-mcp-http"
BRIDGE_SCRIPT = REPO_ROOT / "host" / "http_bridge.py"
PY_BASELINE = REPO_ROOT / "bench" / "baseline.py"
NODE_BASELINE = REPO_ROOT / "bench" / "baseline.mjs"

WARMUP_ITEMS = 5
TRIALS = 3

ALL_RUNNERS = (
    "blood_session",
    "blood_oneshot",
    "blood_http_bridge",
    "python_session",
    "python_oneshot",
    "python_http",
    "node_session",
    "node_oneshot",
    "node_http",
)

CSV_FIELDS = [
    "trial",
    "runner",
    "item_id",
    "category",
    "probe",
    "expected_status",
    "actual_status",
    "expected_ok",
    "actual_ok",
    "expected_error_class",
    "latency_ms",
    "response_hash",
    "trial_wall_ms",
]

_SESS_RE = re.compile(r"mcp-sess-\d+")
_TASK_RE = re.compile(r"task-mcp-sess-\d+-\d+")
_SUB_RE = re.compile(r"sub-mcp-sess-\d+-\d+")
_SSE_ID_RE = re.compile(r"mcp-sess-\d+-(\d+)")
_LISTENING_RE = re.compile(r"^listening on http://\[?([^\]:]+)\]?:(\d+)/mcp$")


def _subproc_env() -> dict[str, str]:
    env = os.environ.copy()
    env["BLOOD_TOOLCHAIN_AUTO"] = "0"
    env["BLOOD_OFFLINE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def load_workload() -> tuple[list[dict[str, Any]], str]:
    if not FIXTURES_PATH.is_file():
        raise FileNotFoundError(f"Missing fixture file: {FIXTURES_PATH}")
    raw_bytes = FIXTURES_PATH.read_bytes()
    workload_hash = hashlib.sha256(raw_bytes).hexdigest()
    items: list[dict[str, Any]] = []
    for line in raw_bytes.decode("utf-8").splitlines():
        s = line.strip()
        if s:
            items.append(json.loads(s))
    if len(items) != 500:
        raise ValueError(f"Expected 500 workload items, found {len(items)}")
    return items, workload_hash


def _substitute_str(text: str, sid: str, tid: str) -> str:
    if "{{SESSION_ID}}" in text:
        text = text.replace("{{SESSION_ID}}", sid)
    if "{{TASK_ID}}" in text:
        text = text.replace("{{TASK_ID}}", tid)
    return text


def substitute_req(req: dict[str, Any], sid: str, tid: str) -> dict[str, Any]:
    return {
        "method": req["method"],
        "path": req["path"],
        "headers": [
            {"name": h["name"], "value": _substitute_str(h["value"], sid, tid)}
            for h in req["headers"]
        ],
        "body": _substitute_str(req["body"], sid, tid),
        "now_ms": req["now_ms"],
        "remote_is_loopback": req["remote_is_loopback"],
    }


def extract_ids_from_resp(resp: dict[str, Any], sid: str, tid: str) -> tuple[str, str]:
    if resp.get("session_id"):
        sid = str(resp["session_id"])
    body = resp.get("body", "")
    if isinstance(body, str) and '"taskId":"' in body:
        m = _TASK_RE.search(body)
        if m:
            tid = m.group(0)
    return sid, tid


def _normalize_dynamic_str(s: str) -> str:
    s = _TASK_RE.sub("task-mcp-sess-X-Y", s)
    s = _SUB_RE.sub("sub-mcp-sess-X-Y", s)
    s = _SSE_ID_RE.sub(r"mcp-sess-X-\1", s)
    s = _SESS_RE.sub("mcp-sess-X", s)
    return s


def _normalize_json_value(val: Any) -> Any:
    if isinstance(val, str):
        return _normalize_dynamic_str(val)
    if isinstance(val, list):
        return [_normalize_json_value(x) for x in val]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        is_jsonrpc_err = "code" in val and "message" in val and len(val) == 2 and isinstance(val["code"], int)
        is_http_err = "error" in val and "detail" in val and len(val) == 2 and isinstance(val["error"], str)
        for k, v in val.items():
            if k in ("createdAt", "lastUpdatedAt") and isinstance(v, int):
                out[k] = 0
            elif is_jsonrpc_err and k == "message" and isinstance(v, str):
                out[k] = "<err>"
            elif is_http_err and k == "detail" and isinstance(v, str):
                out[k] = "<detail>"
            else:
                out[k] = _normalize_json_value(v)
        return out
    return val


def normalize_body_for_hash(content_type: str, body: str) -> str:
    if not body:
        return ""
    if content_type == "application/json":
        try:
            doc = json.loads(body)
            norm = _normalize_json_value(doc)
            return json.dumps(norm, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        except Exception:
            return _normalize_dynamic_str(body)
    if content_type == "text/event-stream":
        lines_out: list[str] = []
        for line in body.split("\n"):
            if line.startswith("data: "):
                raw_json = line[6:]
                try:
                    doc = json.loads(raw_json)
                    norm = _normalize_json_value(doc)
                    lines_out.append("data: " + json.dumps(norm, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
                except Exception:
                    lines_out.append("data: " + _normalize_dynamic_str(raw_json))
            else:
                lines_out.append(_normalize_dynamic_str(line))
        return "\n".join(lines_out)
    return _normalize_dynamic_str(body)


def canonical_response_hash(resp: dict[str, Any]) -> str:
    status = int(resp["status"])
    ct = resp.get("content_type") or ""
    body = resp.get("body") or ""
    has_sid = bool(resp.get("session_id"))
    proto_ver = resp.get("protocol_version")
    payload = {
        "status": status,
        "content_type": ct,
        "has_session_id": has_sid,
        "protocol_version": proto_ver,
        "body": normalize_body_for_hash(ct, body),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def is_response_ok(resp: dict[str, Any]) -> bool:
    status = int(resp["status"])
    if status >= 400:
        return False
    ct = resp.get("content_type") or ""
    body = resp.get("body") or ""
    if ct == "application/json" and body:
        try:
            doc = json.loads(body)
            if isinstance(doc, dict) and "error" in doc:
                return False
            if isinstance(doc, list) and any(isinstance(el, dict) and "error" in el for el in doc):
                return False
        except Exception:
            return False
    return True


def make_record(
    trial: int,
    runner: str,
    item: dict[str, Any],
    resp: dict[str, Any],
    latency_ms: float,
) -> dict[str, Any]:
    actual_status = int(resp["status"])
    actual_ok = is_response_ok(resp)
    return {
        "trial": trial,
        "runner": runner,
        "item_id": item["id"],
        "category": item["category"],
        "probe": item["probe"],
        "expected_status": int(item["expected_status"]),
        "actual_status": actual_status,
        "expected_ok": int(bool(item["expected_ok"])),
        "actual_ok": int(actual_ok),
        "expected_error_class": item["expected_error_class"],
        "latency_ms": f"{latency_ms:.6f}",
        "response_hash": canonical_response_hash(resp),
        "trial_wall_ms": "0",
    }


class SessionProcess:
    def __init__(self, cmd: list[str]) -> None:
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_subproc_env(),
            bufsize=0,
        )
        self._rx = bytearray()

    def close(self) -> None:
        if self.proc.stdin and not self.proc.stdin.closed:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5.0)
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
                    raise TimeoutError("Timed out reading from session runner")
                if not sel.select(timeout=rem):
                    raise TimeoutError("Timed out reading from session runner")
                chunk = os.read(fd, 65536)
                if not chunk:
                    stderr = self.proc.stderr.read().decode("utf-8", errors="replace") if self.proc.stderr else ""
                    raise RuntimeError(f"Session runner EOF: {stderr!r}")
                self._rx.extend(chunk)
        finally:
            sel.close()

    def send_cmd_bytes(self, line_bytes: bytes) -> dict[str, Any]:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line_bytes)
        self.proc.stdin.flush()
        out_line = self._readline()
        return json.loads(out_line.decode("utf-8"))


def run_session_runner(
    runner_name: str,
    cmd: list[str],
    items: list[dict[str, Any]],
    trial: int,
) -> list[dict[str, Any]]:
    sess = SessionProcess(cmd)
    records: list[dict[str, Any]] = []
    try:
        # Warmup
        for it in items[:WARMUP_ITEMS]:
            sid = ""
            tid = ""
            for sreq in it["setup"]:
                req_sub = substitute_req(sreq, sid, tid)
                raw = json.dumps({"op": "http", "req": req_sub}, separators=(",", ":")).encode("utf-8") + b"\n"
                env = sess.send_cmd_bytes(raw)
                sid, tid = extract_ids_from_resp(env["response"], sid, tid)
            req_sub = substitute_req(it["req"], sid, tid)
            raw = json.dumps({"op": "http", "req": req_sub}, separators=(",", ":")).encode("utf-8") + b"\n"
            sess.send_cmd_bytes(raw)

        # Reset engine state cleanly before timed run
        reset_env = sess.send_cmd_bytes(b'{"op":"reset"}\n')
        if not reset_env.get("ok"):
            raise RuntimeError(f"{runner_name} reset failed: {reset_env!r}")

        t_wall_ns = 0
        for it in items:
            sid = ""
            tid = ""
            for sreq in it["setup"]:
                req_sub = substitute_req(sreq, sid, tid)
                raw = json.dumps({"op": "http", "req": req_sub}, separators=(",", ":")).encode("utf-8") + b"\n"
                env = sess.send_cmd_bytes(raw)
                if not env.get("ok"):
                    raise RuntimeError(f"{runner_name} setup failed item={it['id']}: {env!r}")
                sid, tid = extract_ids_from_resp(env["response"], sid, tid)

            req_sub = substitute_req(it["req"], sid, tid)
            raw = json.dumps({"op": "http", "req": req_sub}, separators=(",", ":")).encode("utf-8") + b"\n"
            t0 = time.perf_counter_ns()
            env = sess.send_cmd_bytes(raw)
            t1 = time.perf_counter_ns()
            if not env.get("ok") or "response" not in env:
                raise RuntimeError(f"{runner_name} failed item={it['id']}: {env!r}")
            dt_ns = t1 - t0
            t_wall_ns += dt_ns
            records.append(make_record(trial, runner_name, it, env["response"], dt_ns / 1_000_000.0))

        wall_str = f"{t_wall_ns / 1_000_000.0:.6f}"
        for rec in records:
            rec["trial_wall_ms"] = wall_str
    finally:
        sess.close()
    return records


def run_oneshot_runner(
    runner_name: str,
    cmd: list[str],
    items: list[dict[str, Any]],
    oneshot_payloads: list[bytes],
    trial: int,
) -> list[dict[str, Any]]:
    env = _subproc_env()

    for i in range(WARMUP_ITEMS):
        subprocess.run(cmd, input=oneshot_payloads[i], capture_output=True, env=env, check=False)

    records: list[dict[str, Any]] = []
    t_wall_ns = 0
    for it, payload in zip(items, oneshot_payloads):
        t0 = time.perf_counter_ns()
        proc = subprocess.run(cmd, input=payload, capture_output=True, env=env, check=False)
        t1 = time.perf_counter_ns()
        if proc.returncode not in (0, 1):
            raise RuntimeError(
                f"{runner_name} failed rc={proc.returncode} item={it['id']} "
                f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
            )
        dt_ns = t1 - t0
        t_wall_ns += dt_ns
        out = json.loads(proc.stdout.decode("utf-8"))
        resp = out["responses"][-1]
        records.append(make_record(trial, runner_name, it, resp, dt_ns / 1_000_000.0))

    wall_str = f"{t_wall_ns / 1_000_000.0:.6f}"
    for rec in records:
        rec["trial_wall_ms"] = wall_str
    return records


class KeepAliveHttpClient:
    """Minimal raw HTTP/1.1 keep-alive socket client preserving exact request headers."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.sock: socket.socket | None = None
        self.buf = bytearray()

    def connect(self) -> None:
        self.close()
        s = socket.create_connection((self.host, self.port), timeout=10.0)
        s.settimeout(10.0)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock = s
        self.buf.clear()

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self.buf.clear()

    def _read_exact(self, n: int) -> bytes:
        assert self.sock is not None
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("Socket closed prematurely")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def _read_until_headers(self) -> tuple[bytes, bytes]:
        assert self.sock is not None
        while True:
            idx = self.buf.find(b"\r\n\r\n")
            if idx != -1:
                head = bytes(self.buf[:idx])
                del self.buf[: idx + 4]
                return head, b""
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("Socket closed before HTTP headers")
            self.buf.extend(chunk)

    def request_bytes(self, wire_bytes: bytes) -> dict[str, Any]:
        for attempt in range(2):
            if self.sock is None:
                self.connect()
            assert self.sock is not None
            try:
                self.sock.sendall(wire_bytes)
                head_bytes, _ = self._read_until_headers()
                head_lines = head_bytes.decode("iso-8859-1").split("\r\n")
                status_parts = head_lines[0].split(" ", 2)
                status = int(status_parts[1])
                hdr_map: dict[str, str] = {}
                conn_close = False
                for hl in head_lines[1:]:
                    if ":" in hl:
                        k, v = hl.split(":", 1)
                        kl = k.strip().lower()
                        val = v.strip()
                        hdr_map[kl] = val
                        if kl == "connection" and val.lower() == "close":
                            conn_close = True
                if status == 204:
                    body_bytes = b""
                elif "content-length" in hdr_map:
                    cl = int(hdr_map["content-length"])
                    body_bytes = self._read_exact(cl) if cl > 0 else b""
                else:
                    body_bytes = b""
                if conn_close:
                    self.close()
                return {
                    "status": status,
                    "content_type": hdr_map.get("content-type", ""),
                    "body": body_bytes.decode("utf-8", errors="replace"),
                    "session_id": hdr_map.get("mcp-session-id"),
                    "protocol_version": hdr_map.get("mcp-protocol-version"),
                }
            except (EOFError, OSError):
                self.close()
                if attempt == 1:
                    raise
        raise RuntimeError("Unreachable")


def encode_http_request(req: dict[str, Any]) -> bytes:
    method = req["method"]
    path = req["path"]
    body_bytes = req["body"].encode("utf-8") if req["body"] else b""
    lines = [f"{method} {path} HTTP/1.1"]
    has_cl = False
    for h in req["headers"]:
        if h["name"].lower() == "content-length":
            has_cl = True
        lines.append(f"{h['name']}: {h['value']}")
    if method == "POST" and not has_cl:
        lines.append(f"Content-Length: {len(body_bytes)}")
    lines.append("Connection: keep-alive")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body_bytes


def run_http_runner(
    runner_name: str,
    server_cmd: list[str],
    items: list[dict[str, Any]],
    trial: int,
) -> list[dict[str, Any]]:
    proc = subprocess.Popen(
        server_cmd,
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_subproc_env(),
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().decode("utf-8", errors="replace").strip()
    m = _LISTENING_RE.match(line)
    if not m:
        stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        proc.kill()
        proc.wait()
        raise RuntimeError(f"{runner_name} server failed to start: stdout={line!r}, stderr={stderr!r}")

    host = m.group(1)
    port = int(m.group(2))
    client = KeepAliveHttpClient(host, port)
    records: list[dict[str, Any]] = []
    try:
        client.connect()
        # Warmup
        for it in items[:WARMUP_ITEMS]:
            sid = ""
            tid = ""
            for sreq in it["setup"]:
                req_sub = substitute_req(sreq, sid, tid)
                resp = client.request_bytes(encode_http_request(req_sub))
                sid, tid = extract_ids_from_resp(resp, sid, tid)
            req_sub = substitute_req(it["req"], sid, tid)
            client.request_bytes(encode_http_request(req_sub))

        t_wall_ns = 0
        for it in items:
            sid = ""
            tid = ""
            for sreq in it["setup"]:
                req_sub = substitute_req(sreq, sid, tid)
                resp = client.request_bytes(encode_http_request(req_sub))
                sid, tid = extract_ids_from_resp(resp, sid, tid)

            req_sub = substitute_req(it["req"], sid, tid)
            wire = encode_http_request(req_sub)
            t0 = time.perf_counter_ns()
            resp = client.request_bytes(wire)
            t1 = time.perf_counter_ns()
            dt_ns = t1 - t0
            t_wall_ns += dt_ns
            records.append(make_record(trial, runner_name, it, resp, dt_ns / 1_000_000.0))

        wall_str = f"{t_wall_ns / 1_000_000.0:.6f}"
        for rec in records:
            rec["trial_wall_ms"] = wall_str
    finally:
        client.close()
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait(timeout=2.0)
    return records


def collect_environment(workload_hash: str) -> dict[str, Any]:
    def run_out(args: list[str]) -> str:
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=5)
            return p.stdout.strip()
        except Exception:
            return "unknown"

    env = _subproc_env()
    blood_ver = subprocess.run(
        [os.environ.get("BLOOD_BIN", os.path.expanduser("~/.blood/bin/blood")), "--version"],
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()
    py_ver = run_out([sys.executable, "--version"])
    node_ver = run_out(["node", "--version"])
    cpu_brand = run_out(["sysctl", "-n", "machdep.cpu.brand_string"])
    ncpu = run_out(["sysctl", "-n", "hw.ncpu"])
    mem_bytes = run_out(["sysctl", "-n", "hw.memsize"])
    os_ver = run_out(["sw_vers", "-productVersion"])
    os_build = run_out(["sw_vers", "-buildVersion"])

    mem_gib = round(int(mem_bytes) / (1024 ** 3), 1) if mem_bytes.isdigit() else 0
    return {
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hardware": cpu_brand or platform.machine(),
        "arch": platform.machine(),
        "cpus": int(ncpu) if ncpu.isdigit() else os.cpu_count(),
        "memory_bytes": int(mem_bytes) if mem_bytes.isdigit() else 0,
        "memory_gib": mem_gib,
        "os": f"macOS {os_ver} ({os_build})",
        "runtimes": {
            "blood": blood_ver,
            "python": py_ver,
            "node": f"Node.js {node_ver}",
        },
        "warmup_items": WARMUP_ITEMS,
        "trials": TRIALS,
        "items_per_trial": 500,
        "interleaved": True,
        "fixture": "bench/fixtures/requests_500.jsonl",
        "workload_sha256": workload_hash,
        "runners": list(ALL_RUNNERS),
    }


def build_oneshot_payloads(items: list[dict[str, Any]]) -> list[bytes]:
    payloads: list[bytes] = []
    for it in items:
        reqs = [
            substitute_req(s, "mcp-sess-1", "task-mcp-sess-1-1")
            for s in it["setup"]
        ]
        reqs.append(substitute_req(it["req"], "mcp-sess-1", "task-mcp-sess-1-1"))
        payloads.append(json.dumps({"requests": reqs}, separators=(",", ":")).encode("utf-8"))
    return payloads


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run 3-trial interleaved MCP Streamable HTTP benchmarks.")
    parser.add_argument(
        "--runners",
        default=",".join(ALL_RUNNERS),
        help="Comma-separated subset of runners to execute.",
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=TRIALS,
        help="Number of trials to execute (default: 3).",
    )
    parser.add_argument(
        "--dry-write",
        action="store_true",
        help="Do not overwrite bench/results/*.csv and environment.json (useful for before/intermediate probes).",
    )
    args = parser.parse_args(argv)

    selected = [r.strip() for r in args.runners.split(",") if r.strip()]
    for r in selected:
        if r not in ALL_RUNNERS:
            raise ValueError(f"Unknown runner: {r}")
    selected_set = set(selected)

    if not BLOOD_BIN.is_file():
        raise FileNotFoundError(f"Missing built Blood binary: {BLOOD_BIN}")

    items, workload_hash = load_workload()
    oneshot_payloads = build_oneshot_payloads(items)

    if not args.dry_write:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        for old_csv in RESULTS_DIR.glob("*.csv"):
            old_csv.unlink()
        env_meta = collect_environment(workload_hash)
        (RESULTS_DIR / "environment.json").write_text(
            json.dumps(env_meta, indent=2) + "\n", encoding="utf-8"
        )

    runner_specs = {
        "blood_session": ("session", [str(BLOOD_BIN), "--session"]),
        "blood_oneshot": ("oneshot", [str(BLOOD_BIN), "dispatch"]),
        "blood_http_bridge": (
            "http",
            [sys.executable, "-I", str(BRIDGE_SCRIPT), "--host", "127.0.0.1", "--port", "0", "--bin", str(BLOOD_BIN)],
        ),
        "python_session": ("session", [sys.executable, "-I", str(PY_BASELINE), "--session"]),
        "python_oneshot": ("oneshot", [sys.executable, "-I", str(PY_BASELINE), "dispatch"]),
        "python_http": ("http", [sys.executable, "-I", str(PY_BASELINE), "--http", "--host", "127.0.0.1", "--port", "0"]),
        "node_session": ("session", ["node", str(NODE_BASELINE), "--session"]),
        "node_oneshot": ("oneshot", ["node", str(NODE_BASELINE), "dispatch"]),
        "node_http": ("http", ["node", str(NODE_BASELINE), "--http", "--host", "127.0.0.1", "--port", "0"]),
    }

    orders = [
        ("blood", "python", "node"),
        ("python", "node", "blood"),
        ("node", "blood", "python"),
    ]

    for trial in range(1, args.trials + 1):
        trial_rows: list[dict[str, Any]] = []
        rt_order = orders[(trial - 1) % len(orders)]
        print(f"=== Trial {trial}/{args.trials} (runtime order: {', '.join(rt_order)}) ===", flush=True)
        for rt in rt_order:
            candidates = (
                (f"{rt}_session", f"{rt}_oneshot", "blood_http_bridge" if rt == "blood" else f"{rt}_http")
            )
            for runner_name in candidates:
                if runner_name not in selected_set:
                    continue
                kind, cmd = runner_specs[runner_name]
                if kind == "session":
                    rows = run_session_runner(runner_name, cmd, items, trial)
                elif kind == "oneshot":
                    rows = run_oneshot_runner(runner_name, cmd, items, oneshot_payloads, trial)
                else:
                    rows = run_http_runner(runner_name, cmd, items, trial)
                trial_rows.extend(rows)

                lats = sorted(float(r["latency_ms"]) for r in rows)
                med = lats[len(lats) // 2]
                p95 = lats[int((len(lats) - 1) * 0.95)]
                p99 = lats[int((len(lats) - 1) * 0.99)]
                wall = float(rows[0]["trial_wall_ms"])
                rps = len(rows) / (wall / 1000.0)
                print(
                    f"  [{runner_name:<17}] wall={wall:8.2f}ms  med={med:.4f}ms  p95={p95:.4f}ms  p99={p99:.4f}ms  ({rps:8.1f} req/s)",
                    flush=True,
                )

        if not args.dry_write:
            out_csv = RESULTS_DIR / f"trial_{trial}.csv"
            with out_csv.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
                writer.writeheader()
                writer.writerows(trial_rows)
            print(f"Wrote {len(trial_rows)} rows -> {out_csv}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
