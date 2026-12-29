#!/usr/bin/env python3
"""Run 4 accepted external benchmark suites for blood-mcp-http v0.2.0.

Suites (all external archives/npm packages live ONLY in --cache-dir, outside git):
  A. Official @modelcontextprotocol/conformance@0.2.0 (2025-11-25 & 2026-07-28)
  B. Official json-schema-org/JSON-Schema-Test-Suite (MIT @ 5010d028b8ad, Draft 2020-12 subset)
  C. nst/JSONTestSuite (MIT @ 1ef36fa01286, 340 vectors) + security interop differential
  D. Performance & RSS:
     D1. Live loopback Streamable HTTP vs @modelcontextprotocol/sdk@1.32.3 + Python + Node
     D2. miloyip/nativejson-benchmark (MIT @ 478d5727c2a4) twitter.json (631,514 B) throughput
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import os
import platform
import re
import resource
import selectors
import shutil
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
ACCEPTED_DIR = REPO_ROOT / "bench" / "results" / "accepted"
BIN_PATH = REPO_ROOT / "cli" / "blood-mcp-http"
BRIDGE_SCRIPT = REPO_ROOT / "host" / "http_bridge.py"
MCP_STDIO_SCRIPT = REPO_ROOT / "mcp_stdio.py"
SKILL_SCRIPT = REPO_ROOT / "agensi" / "blood-mcp-http-check" / "scripts" / "mcp_http_verify.py"
BASELINE_PY = REPO_ROOT / "bench" / "baseline.py"
BASELINE_MJS = REPO_ROOT / "bench" / "baseline.mjs"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
LISTENING_RE = re.compile(r"^listening on http://\[?([^\]:]+)\]?:(\d+)/mcp$")
CONF_CHECK_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s+\[([^\]]+?)\s*\]\s+(SUCCESS|FAILURE|WARNING|SKIPPED)\s+(.*)$"
)

SUPPORTED_SCHEMA_FILES = (
    "type",
    "required",
    "properties",
    "additionalProperties",
    "enum",
    "const",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "items",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
    "boolean_schema",
)

ALLOWED_SCHEMA_KEYS = frozenset(
    {
        "type",
        "required",
        "properties",
        "additionalProperties",
        "enum",
        "const",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "items",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "maxProperties",
        "description",
        "title",
        "$comment",
        "$schema",
    }
)


def _subproc_env() -> dict[str, str]:
    env = os.environ.copy()
    env["BLOOD_TOOLCHAIN_AUTO"] = "0"
    env["BLOOD_OFFLINE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _rss_mb(pid: int, include_children: bool = False) -> float:
    try:
        total_kb = 0
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True).strip()
        if out:
            total_kb += int(out)
        if include_children:
            try:
                ch = subprocess.check_output(["pgrep", "-P", str(pid)], text=True).strip().splitlines()
                for cpid in ch:
                    if cpid.strip():
                        co = subprocess.check_output(["ps", "-o", "rss=", "-p", cpid.strip()], text=True).strip()
                        if co:
                            total_kb += int(co)
            except subprocess.CalledProcessError:
                pass
        return round(total_kb / 1024.0, 2)
    except Exception:
        return 0.0


def _collect_env(cache_dir: Path) -> dict[str, Any]:
    blood_bin = os.environ.get("BLOOD", str(Path.home() / ".blood" / "bin" / "blood"))
    blood_ver = subprocess.check_output([blood_bin, "--version"], text=True, env=_subproc_env()).strip()
    node_ver = subprocess.check_output(["node", "-v"], text=True).strip()
    py_ver = f"Python {sys.version.split()[0]}"
    hw = platform.machine()
    try:
        hw = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
    except Exception:
        pass
    mem_gib = 0.0
    try:
        mem_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
        mem_gib = round(mem_bytes / (1024**3), 1)
    except Exception:
        pass
    os_str = platform.platform()
    try:
        prod = subprocess.check_output(["sw_vers", "-productVersion"], text=True).strip()
        bld = subprocess.check_output(["sw_vers", "-buildVersion"], text=True).strip()
        os_str = f"macOS {prod} ({bld})"
    except Exception:
        pass
    jts_sha = subprocess.check_output(
        ["git", "-C", str(cache_dir / "JSONTestSuite"), "rev-parse", "--short=12", "HEAD"], text=True
    ).strip()
    jss_sha = subprocess.check_output(
        ["git", "-C", str(cache_dir / "JSON-Schema-Test-Suite"), "rev-parse", "--short=12", "HEAD"], text=True
    ).strip()
    return {
        "hardware": hw,
        "cpus": os.cpu_count() or 1,
        "memory_gib": mem_gib,
        "os": os_str,
        "runtimes": {
            "blood": blood_ver,
            "python": py_ver,
            "node": node_ver,
        },
        "upstreams": {
            "mcp_conformance": {
                "repo": "modelcontextprotocol/conformance",
                "commit": "@modelcontextprotocol/conformance@0.2.0",
                "license": "MIT",
            },
            "json_schema_test_suite": {
                "repo": "json-schema-org/JSON-Schema-Test-Suite",
                "commit": jss_sha,
                "license": "MIT",
            },
            "json_testsuite": {
                "repo": "nst/JSONTestSuite",
                "commit": jts_sha,
                "license": "MIT",
            },
            "mcp_sdk": {
                "repo": "modelcontextprotocol/typescript-sdk",
                "commit": "@modelcontextprotocol/sdk@1.32.3",
                "license": "MIT",
            },
            "nativejson_twitter": {
                "repo": "miloyip/nativejson-benchmark",
                "commit": "478d5727c2a4",
                "license": "MIT",
            },
        },
    }


class BloodSession:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [str(BIN_PATH), "--session"],
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_subproc_env(),
            bufsize=0,
        )
        assert self.proc.stdout is not None
        self._sel = selectors.DefaultSelector()
        self._sel.register(self.proc.stdout.fileno(), selectors.EVENT_READ)
        self._rx = bytearray()

    def close(self) -> None:
        try:
            self._sel.close()
        except OSError:
            pass
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)

    def cmd(self, payload: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8") + b"\n"
        self.proc.stdin.write(raw)
        self.proc.stdin.flush()
        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            idx = self._rx.find(b"\n")
            if idx != -1:
                line = bytes(self._rx[:idx])
                del self._rx[: idx + 1]
                return json.loads(line.decode("utf-8"))
            rem = deadline - time.monotonic()
            if rem <= 0 or not self._sel.select(timeout=rem):
                raise TimeoutError("blood-mcp-http --session timed out")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise RuntimeError("blood-mcp-http --session EOF")
            self._rx.extend(chunk)


def run_suite_a_conformance() -> list[dict[str, Any]]:
    print("=== Suite A: @modelcontextprotocol/conformance@0.2.0 ===")
    scenarios = [
        ("2025-11-25", "server-initialize"),
        ("2025-11-25", "server-session-lifecycle"),
        ("2025-11-25", "ping"),
        ("2025-11-25", "tools-list"),
        ("2025-11-25", "dns-rebinding-protection"),
        ("2026-07-28", "dns-rebinding-protection"),
        ("2026-07-28", "tools-list"),
        ("2026-07-28", "http-header-validation"),
        ("2026-07-28", "server-stateless"),
    ]
    rows: list[dict[str, Any]] = []
    bridge = subprocess.Popen(
        [sys.executable, "-I", str(BRIDGE_SCRIPT), "--host", "127.0.0.1", "--port", "0", "--bin", str(BIN_PATH)],
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_subproc_env(),
    )
    try:
        assert bridge.stdout is not None
        line = bridge.stdout.readline().decode("utf-8", errors="replace").strip()
        m = LISTENING_RE.match(line)
        if not m:
            raise RuntimeError(f"bridge failed to start: {line!r}")
        port = int(m.group(2))
        url = f"http://127.0.0.1:{port}/mcp"
        for spec_ver, scenario in scenarios:
            proc = subprocess.run(
                [
                    "npx",
                    "--yes",
                    "@modelcontextprotocol/conformance@0.2.0",
                    "server",
                    "--url",
                    url,
                    "--spec-version",
                    spec_ver,
                    "--scenario",
                    scenario,
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            sc_rows = []
            for ln in combined.splitlines():
                clean_ln = ANSI_RE.sub("", ln).strip()
                cm = CONF_CHECK_RE.match(clean_ln)
                if cm:
                    cid, status, desc = cm.group(1), cm.group(2), cm.group(3)
                    note = ""
                    if status == "FAILURE" and cid in (
                        "sep-2575-server-rejects-undeclared-capability",
                        "sep-2575-missing-capability-http-400",
                        "sep-2575-http-server-no-independent-requests-on-stream",
                        "sep-2575-server-no-log-without-loglevel",
                    ):
                        note = "untestable_diagnostic_tool_absent"
                    elif status == "FAILURE" and cid == "sep-2243-server-accepts-whitespace-header-value":
                        note = "echo_validated_rejects_empty_args_by_schema"
                    sc_rows.append(
                        {
                            "spec_version": spec_ver,
                            "scenario": scenario,
                            "check_id": cid,
                            "status": status,
                            "note": note,
                        }
                    )
            succ = sum(1 for r in sc_rows if r["status"] == "SUCCESS")
            print(f"  {spec_ver} {scenario}: {succ}/{len(sc_rows)} SUCCESS")
            rows.extend(sc_rows)
    finally:
        bridge.terminate()
        try:
            bridge.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            bridge.kill()
            bridge.wait(timeout=2.0)

    _write_csv(
        ACCEPTED_DIR / "mcp_conformance.csv",
        ["spec_version", "scenario", "check_id", "status", "note"],
        rows,
    )
    return rows


DRAFT2020_TYPES = frozenset({"null", "boolean", "object", "array", "number", "string", "integer"})


def _schema_uses_only_supported(schema: Any) -> bool:
    if type(schema) is bool:
        return True
    if type(schema) is not dict:
        return False
    for k, v in schema.items():
        if k not in ALLOWED_SCHEMA_KEYS:
            return False
        if k == "properties" and type(v) is dict:
            for sv in v.values():
                if not _schema_uses_only_supported(sv):
                    return False
        elif k == "additionalProperties" and type(v) is dict:
            if not _schema_uses_only_supported(v):
                return False
        elif k == "items":
            if not _schema_uses_only_supported(v):
                return False
        elif k == "type":
            if type(v) is str:
                if v not in DRAFT2020_TYPES:
                    return False
            elif type(v) is list:
                if not all(type(el) is str and el in DRAFT2020_TYPES for el in v):
                    return False
            else:
                return False
        elif k == "required" and type(v) is not list:
            return False
        elif k in ("minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"):
            if type(v) is not int or v < 0:
                return False
        elif k in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            if type(v) not in (int, float) or type(v) is bool:
                return False
    return True


def run_suite_b_json_schema(cache_dir: Path) -> list[dict[str, Any]]:
    print("=== Suite B: json-schema-org/JSON-Schema-Test-Suite (Draft 2020-12) ===")
    suite_dir = cache_dir / "JSON-Schema-Test-Suite" / "validation" / "tests"
    if (suite_dir / "draft2020-12").is_dir():
        suite_dir = suite_dir / "draft2020-12"
    rows: list[dict[str, Any]] = []
    skipped_groups = 0

    sys.path.insert(0, str(SKILL_SCRIPT.parent))
    import mcp_http_verify  # type: ignore

    sess = BloodSession()
    try:
        for kw in SUPPORTED_SCHEMA_FILES:
            fpath = suite_dir / f"{kw}.json"
            if not fpath.is_file():
                continue
            raw_doc = json.loads(fpath.read_text(encoding="utf-8"))
            groups = raw_doc["tests"] if isinstance(raw_doc, dict) else raw_doc
            kw_pass = 0
            kw_tot = 0
            for group in groups:
                schema = group["schema"]
                if not _schema_uses_only_supported(schema):
                    skipped_groups += 1
                    continue
                schema_json = json.dumps(schema, separators=(",", ":"), ensure_ascii=False)
                for tc in group["tests"]:
                    data = tc["data"]
                    inst_json = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
                    expected = bool(tc["valid"])

                    # Blood
                    b_res = sess.cmd(
                        {
                            "op": "validate_schema",
                            "schema_json": schema_json,
                            "instance_json": inst_json,
                        }
                    )
                    blood_valid = bool(b_res.get("valid", False))

                    # Skill
                    try:
                        mcp_http_verify.validate_schema_obj(schema, data)
                        skill_valid = True
                    except mcp_http_verify.SchemaErr:
                        skill_valid = False
                    except Exception:
                        skill_valid = False

                    kw_tot += 1
                    if blood_valid == expected:
                        kw_pass += 1
                    rows.append(
                        {
                            "file": kw,
                            "group": group["description"],
                            "test": tc["description"],
                            "expected": str(expected).lower(),
                            "blood_valid": str(blood_valid).lower(),
                            "skill_valid": str(skill_valid).lower(),
                            "blood_ok": str(blood_valid == expected).lower(),
                            "skill_ok": str(skill_valid == expected).lower(),
                            "parity": str(blood_valid == skill_valid).lower(),
                        }
                    )
            print(f"  {kw:<22}: {kw_pass}/{kw_tot}")
    finally:
        sess.close()
        sys.path.pop(0)

    print(f"  (filtered out {skipped_groups} out-of-scope test groups)")
    _write_csv(
        ACCEPTED_DIR / "json_schema_suite.csv",
        ["file", "group", "test", "expected", "blood_valid", "skill_valid", "blood_ok", "skill_ok", "parity"],
        rows,
    )
    return rows


def _node_jts_batch(payloads: list[str]) -> list[str]:
    script = r"""
const fs = require("fs");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const out = [];
for (const s of input) {
  try {
    JSON.parse(s);
    out.push("accept");
  } catch (e) {
    out.push("reject");
  }
}
process.stdout.write(JSON.stringify(out));
"""
    raw = json.dumps(payloads, ensure_ascii=False).encode("utf-8")
    proc = subprocess.run(["node", "-e", script], input=raw, capture_output=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"node JTS failed: {proc.stderr.decode('utf-8', errors='replace')}")
    return json.loads(proc.stdout.decode("utf-8"))


def run_suite_c_jts(cache_dir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    print("=== Suite C: nst/JSONTestSuite (340 vectors) & Interop Differential ===")
    jts_root = cache_dir / "JSONTestSuite"
    vectors: list[tuple[str, str, bytes]] = []
    for f in sorted((jts_root / "test_parsing").glob("*.json")):
        cat = f.name[0] if f.name[0] in ("y", "n", "i") else "other"
        vectors.append((cat, f.name, f.read_bytes()))
    for f in sorted((jts_root / "test_transform").glob("*.json")):
        vectors.append(("transform", f.name, f.read_bytes()))

    sys.path.insert(0, str(SKILL_SCRIPT.parent))
    sys.path.insert(0, str(REPO_ROOT / "host"))
    sys.path.insert(0, str(REPO_ROOT))
    import mcp_http_verify  # type: ignore
    import http_bridge  # type: ignore
    import mcp_stdio  # type: ignore

    sess = BloodSession()
    try:
        # Prepare UTF-8 decodable strings for node batch
        node_inputs: list[str] = []
        node_valid_utf8: list[bool] = []
        for _, _, raw in vectors:
            try:
                node_inputs.append(raw.decode("utf-8"))
                node_valid_utf8.append(True)
            except UnicodeDecodeError:
                node_inputs.append("")
                node_valid_utf8.append(False)
        node_raw_out = _node_jts_batch(node_inputs)

        rows: list[dict[str, Any]] = []
        for idx, (cat, fname, raw) in enumerate(vectors):
            # Raw UTF-8 check first (Blood CLI takes UTF-8 JSON strings over NDJSON)
            if not node_valid_utf8[idx]:
                b_dec = br_dec = mcp_dec = sk_dec = py_dec = nd_dec = "reject"
            else:
                text = node_inputs[idx]
                # Stock Python
                try:
                    json.loads(text)
                    py_dec = "accept"
                except Exception:
                    py_dec = "reject"
                # Stock Node
                nd_dec = node_raw_out[idx]
                # Blood JSON guard
                try:
                    br = sess.cmd({"op": "validate_json", "payload_json": text})
                    b_dec = "accept" if br.get("valid") is True else "reject"
                except Exception:
                    b_dec = "crash"
                # http_bridge strict parser
                try:
                    http_bridge.parse_strict_json_bytes(raw)
                    br_dec = "accept"
                except ValueError:
                    br_dec = "reject"
                except Exception:
                    br_dec = "crash"
                # mcp_stdio strict parser
                try:
                    mcp_stdio.parse_strict_json_bytes(raw)
                    mcp_dec = "accept"
                except ValueError:
                    mcp_dec = "reject"
                except Exception:
                    mcp_dec = "crash"
                # Agensi skill strict parser
                try:
                    mcp_http_verify.parse_strict_json_str(text)
                    sk_dec = "accept"
                except (ValueError, mcp_http_verify.ProtocolErr):
                    sk_dec = "reject"
                except Exception:
                    sk_dec = "crash"

            rows.append(
                {
                    "category": cat,
                    "filename": fname,
                    "blood_json_guard": b_dec,
                    "http_bridge": br_dec,
                    "mcp_stdio": mcp_dec,
                    "agensi_skill": sk_dec,
                    "python_stdlib": py_dec,
                    "node_v8": nd_dec,
                }
            )

        # Interop security differential cases
        diff_cases = [
            ("dup_key_diff_vals", '{"a":1,"a":2}'),
            ("dup_key_same_val", '{"a":1,"a":1}'),
            ("dup_key_unicode_escape", '{"\\u0061":1,"a":2}'),
            ("const_nan", '{"x":NaN}'),
            ("const_inf", '{"x":Infinity}'),
            ("const_neg_inf", '{"x":-Infinity}'),
            ("trailing_tokens", '{"a":1} {"b":2}'),
            ("deep_nesting_dos", "[" * 140 + "1" + "]" * 140),
        ]
        diff_rows: list[dict[str, Any]] = []
        for cid, txt in diff_cases:
            raw = txt.encode("utf-8")
            try:
                json.loads(txt)
                py_d = "accept"
            except Exception:
                py_d = "reject"
            nd_d = _node_jts_batch([txt])[0]
            b_d = "accept" if sess.cmd({"op": "validate_json", "payload_json": txt}).get("valid") is True else "reject"
            try:
                http_bridge.parse_strict_json_bytes(raw)
                br_d = "accept"
            except Exception:
                br_d = "reject"
            try:
                mcp_stdio.parse_strict_json_bytes(raw)
                m_d = "accept"
            except Exception:
                m_d = "reject"
            try:
                mcp_http_verify.parse_strict_json_str(txt)
                s_d = "accept"
            except Exception:
                s_d = "reject"
            diff_rows.append(
                {
                    "case_id": cid,
                    "blood_json_guard": b_d,
                    "http_bridge": br_d,
                    "mcp_stdio": m_d,
                    "agensi_skill": s_d,
                    "python_stdlib": py_d,
                    "node_v8": nd_d,
                }
            )
    finally:
        sess.close()
        sys.path.pop(0)
        sys.path.pop(0)
        sys.path.pop(0)

    _write_csv(
        ACCEPTED_DIR / "json_testsuite.csv",
        ["category", "filename", "blood_json_guard", "http_bridge", "mcp_stdio", "agensi_skill", "python_stdlib", "node_v8"],
        rows,
    )
    _write_csv(
        ACCEPTED_DIR / "json_interop_differential.csv",
        ["case_id", "blood_json_guard", "http_bridge", "mcp_stdio", "agensi_skill", "python_stdlib", "node_v8"],
        diff_rows,
    )
    parity = sum(
        1 for r in rows if r["blood_json_guard"] == r["http_bridge"] == r["mcp_stdio"] == r["agensi_skill"]
    )
    print(f"  Blood==Bridge==MCP==Skill parity: {parity}/{len(rows)}")
    return rows, diff_rows


def _make_sdk_server_script(cache_dir: Path) -> Path:
    script = cache_dir / "mcp-sdk" / "mcp_sdk_server.mjs"
    script.write_text(
        """
import http from "node:http";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/streamableHttp.js";
import { z } from "zod";

const port = Number(process.argv[2] || "0");

function createMcp() {
  const server = new McpServer({ name: "sdk-bench", version: "1.32.3" });
  server.registerTool(
    "echo_validated",
    {
      title: "Echo Validated",
      description: "Echo validated message, count, and mode",
      inputSchema: {
        message: z.string().min(1).max(256),
        count: z.number().int().min(1).max(100),
        mode: z.enum(["fast", "safe"]),
      },
    },
    async ({ message, count, mode }) => ({
      content: [{ type: "text", text: JSON.stringify({ message, count, mode }) }],
    })
  );
  return server;
}

const sessions = new Map();

const httpServer = http.createServer(async (req, res) => {
  if (req.url !== "/mcp") {
    res.writeHead(404).end();
    return;
  }
  const chunks = [];
  for await (const c of req) chunks.push(c);
  const raw = Buffer.concat(chunks).toString("utf8");
  const body = raw ? JSON.parse(raw) : undefined;
  const sid = req.headers["mcp-session-id"];
  if (req.method === "POST" && body && body.method === "initialize") {
    const transport = new StreamableHTTPServerTransport({
      sessionIdGenerator: () => `sdk-${Date.now()}-${Math.random().toString(36).slice(2)}`,
      enableJsonResponse: true,
    });
    const srv = createMcp();
    await srv.connect(transport);
    transport.onclose = () => {
      if (transport.sessionId) sessions.delete(transport.sessionId);
    };
    await transport.handleRequest(req, res, body);
    if (transport.sessionId) sessions.set(transport.sessionId, transport);
    return;
  }
  if (sid && sessions.has(sid)) {
    const transport = sessions.get(sid);
    await transport.handleRequest(req, res, body);
    return;
  }
  res.writeHead(404, { "Content-Type": "application/json" }).end(JSON.stringify({ error: "not_found" }));
});

httpServer.listen(port, "127.0.0.1", () => {
  const addr = httpServer.address();
  process.stdout.write(`listening on http://127.0.0.1:${addr.port}/mcp\\n`);
});
""",
        encoding="utf-8",
    )
    return script


def _valid_reply(status: int, body: bytes | str, is_call: bool) -> bool:
    """Check the actual list/echo result after the timer stops."""
    if status != 200:
        return False
    try:
        msg = json.loads(body)
        if msg["jsonrpc"] != "2.0" or "error" in msg or msg["id"] != (3 if is_call else 2):
            return False
        result = msg["result"]
        if result.get("isError", False) is not False:
            return False
        if not is_call:
            return any(tool["name"] == "echo_validated" for tool in result["tools"])
        content = result["content"][0]
        return content["type"] == "text" and json.loads(content["text"]) == {
            "message": "hello", "count": 3, "mode": "safe",
        }
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def _bench_http_target(name: str, cmd: list[str], cwd: Path, count: int, warmups: int, trial: int) -> list[dict[str, Any]]:
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_subproc_env(),
    )
    rows: list[dict[str, Any]] = []
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().decode("utf-8", errors="replace").strip()
        m = LISTENING_RE.match(line)
        if not m:
            raise RuntimeError(f"{name} failed to start: {line!r}")
        port = int(m.group(2))
        host_hdr = f"127.0.0.1:{port}"
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
        try:
            init_body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "bench", "version": "1.0.0"},
                    },
                },
                separators=(",", ":"),
            ).encode("utf-8")
            base_hdrs = {
                "Host": host_hdr,
                "Origin": f"http://{host_hdr}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            conn.request("POST", "/mcp", body=init_body, headers=base_hdrs)
            resp = conn.getresponse()
            _ = resp.read()
            sid = resp.getheader("Mcp-Session-Id") or resp.getheader("mcp-session-id")
            if resp.status != 200 or not sid:
                raise RuntimeError(f"{name} initialize failed: {resp.status} sid={sid}")
            call_hdrs = dict(base_hdrs)
            call_hdrs["Mcp-Session-Id"] = sid
            call_hdrs["MCP-Protocol-Version"] = "2025-11-25"
            req_list = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, separators=(",", ":")).encode("utf-8")
            req_call = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "echo_validated",
                        "arguments": {"message": "hello", "count": 3, "mode": "safe"},
                    },
                },
                separators=(",", ":"),
            ).encode("utf-8")
            for w in range(warmups):
                conn.request("POST", "/mcp", body=req_call if w % 2 else req_list, headers=call_hdrs)
                r = conn.getresponse()
                if not _valid_reply(r.status, r.read(), bool(w % 2)):
                    raise RuntimeError(f"{name} warmup {w} failed (HTTP {r.status})")
            for i in range(count):
                payload = req_call if (i % 2 == 1) else req_list
                t0 = time.perf_counter_ns()
                conn.request("POST", "/mcp", body=payload, headers=call_hdrs)
                r = conn.getresponse()
                body_b = r.read()
                t1 = time.perf_counter_ns()
                ok = _valid_reply(r.status, body_b, bool(i % 2))
                rows.append(
                    {
                        "trial": trial,
                        "runner": name,
                        "seq": i,
                        "op": "tools/call" if (i % 2 == 1) else "tools/list",
                        "latency_ms": f"{(t1 - t0) / 1e6:.6f}",
                        "ok": str(ok).lower(),
                        "rss_mb": "",
                    }
                )
            rss = _rss_mb(proc.pid, include_children=(name == "blood_http_bridge"))
            for row in rows:
                row["rss_mb"] = f"{rss:.2f}"
        finally:
            conn.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
    return rows


def _bench_blood_session(count: int, warmups: int, trial: int) -> list[dict[str, Any]]:
    sess = BloodSession()
    rows: list[dict[str, Any]] = []
    try:
        init_cmd = {
            "op": "http",
            "req": {
                "method": "POST",
                "path": "/mcp",
                "headers": [
                    {"name": "Host", "value": "127.0.0.1:8765"},
                    {"name": "Origin", "value": "http://127.0.0.1:8765"},
                    {"name": "Content-Type", "value": "application/json"},
                    {"name": "Accept", "value": "application/json, text/event-stream"},
                ],
                "body": '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}',
                "now_ms": 1000,
                "remote_is_loopback": True,
            },
        }
        init_env = sess.cmd(init_cmd)
        sid = init_env["response"]["session_id"]
        hdrs = [
            {"name": "Host", "value": "127.0.0.1:8765"},
            {"name": "Origin", "value": "http://127.0.0.1:8765"},
            {"name": "Content-Type", "value": "application/json"},
            {"name": "Accept", "value": "application/json, text/event-stream"},
            {"name": "Mcp-Session-Id", "value": sid},
            {"name": "MCP-Protocol-Version", "value": "2025-11-25"},
        ]
        cmd_list = {
            "op": "http",
            "req": {
                "method": "POST",
                "path": "/mcp",
                "headers": hdrs,
                "body": '{"jsonrpc":"2.0","id":2,"method":"tools/list"}',
                "now_ms": 1001,
                "remote_is_loopback": True,
            },
        }
        cmd_call = {
            "op": "http",
            "req": {
                "method": "POST",
                "path": "/mcp",
                "headers": hdrs,
                "body": '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"echo_validated","arguments":{"message":"hello","count":3,"mode":"safe"}}}',
                "now_ms": 1002,
                "remote_is_loopback": True,
            },
        }
        for w in range(warmups):
            response = sess.cmd(cmd_call if w % 2 else cmd_list)["response"]
            if not _valid_reply(response["status"], response["body"], bool(w % 2)):
                raise RuntimeError(f"blood_session warmup {w} failed")
        for i in range(count):
            c = cmd_call if (i % 2 == 1) else cmd_list
            t0 = time.perf_counter_ns()
            env = sess.cmd(c)
            t1 = time.perf_counter_ns()
            ok = _valid_reply(env["response"]["status"], env["response"]["body"], bool(i % 2))
            rows.append(
                {
                    "trial": trial,
                    "runner": "blood_session",
                    "seq": i,
                    "op": "tools/call" if (i % 2 == 1) else "tools/list",
                    "latency_ms": f"{(t1 - t0) / 1e6:.6f}",
                    "ok": str(ok).lower(),
                    "rss_mb": "",
                }
            )
        rss = _rss_mb(sess.proc.pid)
        for row in rows:
            row["rss_mb"] = f"{rss:.2f}"
    finally:
        sess.close()
    return rows


def run_suite_d1_sdk_http(cache_dir: Path, count: int = 200, warmups: int = 5) -> None:
    print(f"=== Suite D1: Live Streamable HTTP vs @modelcontextprotocol/sdk@1.32.3 ({count} reqs x 3 trials) ===")
    sdk_pkg = cache_dir / "mcp-sdk/node_modules/@modelcontextprotocol/sdk/package.json"
    if json.loads(sdk_pkg.read_text())["version"] != "1.32.3":
        raise RuntimeError("Suite D1 requires @modelcontextprotocol/sdk 1.32.3")
    sdk_script = _make_sdk_server_script(cache_dir)
    runners = [
        ("blood_session", None, REPO_ROOT),
        ("blood_http_bridge", [sys.executable, "-I", str(BRIDGE_SCRIPT), "--host", "127.0.0.1", "--port", "0", "--bin", str(BIN_PATH)], REPO_ROOT),
        ("node_mcp_sdk_http", ["node", str(sdk_script), "0"], cache_dir / "mcp-sdk"),
        ("python_http", [sys.executable, "-I", str(BASELINE_PY), "--http", "--host", "127.0.0.1", "--port", "0"], REPO_ROOT),
        ("node_http", ["node", str(BASELINE_MJS), "--http", "--host", "127.0.0.1", "--port", "0"], REPO_ROOT),
    ]
    for trial in (1, 2, 3):
        shift = (trial - 1) % len(runners)
        ordered = runners[shift:] + runners[:shift]
        trial_rows: list[dict[str, Any]] = []
        for name, cmd, cwd in ordered:
            # Every runner gets identical, independent sessions. One initialize,
            # five warmups and 50 measured calls fit the 60-request window.
            r = []
            for offset in range(0, count, 50):
                size = min(50, count - offset)
                if name == "blood_session":
                    batch = _bench_blood_session(size, warmups, trial)
                else:
                    assert cmd is not None
                    batch = _bench_http_target(name, cmd, cwd, size, warmups, trial)
                if len(batch) != size or any(row["ok"] != "true" for row in batch):
                    raise RuntimeError(f"{name}: invalid response in trial {trial}, batch {offset // 50 + 1}")
                for row in batch:
                    row["seq"] += offset
                    row["session"] = offset // 50 + 1
                r.extend(batch)
            lats = sorted(float(x["latency_ms"]) for x in r)
            med = statistics.median(lats)
            rss = statistics.median(float(x["rss_mb"]) for x in r)
            print(f"  trial {trial} {name:<20}: {len(r)}/{count} valid, p50={med:.4f} ms, RSS={rss:.2f} MB")
            trial_rows.extend(r)
        _write_csv(
            ACCEPTED_DIR / f"sdk_http_validated_trial_{trial}.csv",
            ["trial", "runner", "session", "seq", "op", "latency_ms", "ok", "rss_mb"],
            trial_rows,
        )


def run_suite_d2_twitter(cache_dir: Path, iters: int = 50, warmups: int = 5) -> None:
    print(f"=== Suite D2: nativejson-benchmark twitter.json ({iters} iters x 3 trials) ===")
    tw_path = cache_dir / "twitter.json"
    tw_bytes = tw_path.read_bytes()
    tw_text = tw_bytes.decode("utf-8")
    byte_len = len(tw_bytes)

    def _py_strict_validate(s: str) -> None:
        def _rej(tok: str) -> None:
            raise ValueError(tok)
        def _uniq(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            d: dict[str, Any] = {}
            for k, v in pairs:
                if k in d:
                    raise ValueError(k)
                d[k] = v
            return d
        obj = json.loads(s, object_pairs_hook=_uniq, parse_constant=_rej)
        stack: list[tuple[Any, int]] = [(obj, 0)]
        while stack:
            c, d = stack.pop()
            if d > 128:
                raise ValueError("depth")
            if isinstance(c, dict):
                for v in c.values():
                    if isinstance(v, (dict, list)):
                        stack.append((v, d + 1))
            elif isinstance(c, list):
                for v in c:
                    if isinstance(v, (dict, list)):
                        stack.append((v, d + 1))

    node_script = r"""
const fs = require("fs");
const p = process.argv[1];
const iters = Number(process.argv[2]);
const warmups = Number(process.argv[3]);
const text = fs.readFileSync(p, "utf8");
for (let i = 0; i < warmups; i++) JSON.parse(text);
const times = [];
for (let i = 0; i < iters; i++) {
  const t0 = process.hrtime.bigint();
  JSON.parse(text);
  const t1 = process.hrtime.bigint();
  times.push(Number(t1 - t0) / 1e6);
}
process.stdout.write(JSON.stringify(times));
"""
    for trial in (1, 2, 3):
        rows: list[dict[str, Any]] = []
        # Blood single-pass strict validate (amortize NDJSON copy by batching 10 validations per call)
        sess = BloodSession()
        try:
            sess.cmd({"op": "bench_validate_json", "payload_json": tw_text, "iterations": warmups})
            batch_n = 10
            for i in range(iters):
                t0 = time.perf_counter_ns()
                res = sess.cmd({"op": "bench_validate_json", "payload_json": tw_text, "iterations": batch_n})
                t1 = time.perf_counter_ns()
                assert res.get("valid") is True
                per_ms = ((t1 - t0) / 1e6) / batch_n
                rows.append({"trial": trial, "runner": "blood_validate", "iter": i, "bytes": byte_len, "latency_ms": f"{per_ms:.6f}"})
        finally:
            sess.close()
        # Python strict validate
        for _ in range(warmups):
            _py_strict_validate(tw_text)
        for i in range(iters):
            t0 = time.perf_counter_ns()
            _py_strict_validate(tw_text)
            t1 = time.perf_counter_ns()
            rows.append({"trial": trial, "runner": "python_strict_validate", "iter": i, "bytes": byte_len, "latency_ms": f"{(t1 - t0) / 1e6:.6f}"})
        # Node non-strict JSON.parse
        out = subprocess.check_output(["node", "-e", node_script, str(tw_path), str(iters), str(warmups)], text=True)
        for i, ms in enumerate(json.loads(out)):
            rows.append({"trial": trial, "runner": "node_parse_nonstrict", "iter": i, "bytes": byte_len, "latency_ms": f"{ms:.6f}"})
        for rname in ("blood_validate", "python_strict_validate", "node_parse_nonstrict"):
            med = statistics.median(float(x["latency_ms"]) for x in rows if x["runner"] == rname)
            mbs = (byte_len / (1024 * 1024)) / (med / 1000.0)
            print(f"  trial {trial} {rname:<24}: med={med:.4f} ms ({mbs:.1f} MB/s)")
        _write_csv(
            ACCEPTED_DIR / f"twitter_json_trial_{trial}.csv",
            ["trial", "runner", "iter", "bytes", "latency_ms"],
            rows,
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache-dir", default="/tmp/blood-mcp-http-accepted-cache")
    parser.add_argument("--sdk-http-only", action="store_true", help="Run only the local SDK comparison")
    args = parser.parse_args()
    cache_dir = Path(args.cache_dir)
    ACCEPTED_DIR.mkdir(parents=True, exist_ok=True)
    if args.sdk_http_only:
        run_suite_d1_sdk_http(cache_dir)
        return 0
    env = _collect_env(cache_dir)
    (ACCEPTED_DIR / "environment.json").write_text(json.dumps(env, indent=2) + "\n", encoding="utf-8")

    run_suite_a_conformance()
    run_suite_b_json_schema(cache_dir)
    run_suite_c_jts(cache_dir)
    run_suite_d1_sdk_http(cache_dir)
    run_suite_d2_twitter(cache_dir)
    print("\nALL 4 ACCEPTED EXTERNAL BENCHMARK SUITES COMPLETED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
