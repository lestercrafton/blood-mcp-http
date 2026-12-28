# `blood-mcp-http`

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-lestercrafton-blood-mcp-http-5dab01e1/badge.svg)](https://www.tensorblock.co/mcp/servers/github-lestercrafton-blood-mcp-http-5dab01e1)

Zero-capability, linear-typed **MCP Streamable HTTP** (`2025-03-26`, `2025-06-18`, `2025-11-25`, and `2026-07-28`) protocol engine, bounded CLI, loopback HTTP bridge, and stdio MCP server written in Anomaly's [Blood](https://github.com/anomalyco/blood) programming language (`v0.0.21` with `0.0.25`-compatible idioms), dual-licensed under **MIT OR Apache-2.0**.

> **Status**: Experimental / Pre-alpha (built and verified on `blood 0.0.21 (#6a1e4800, store vintage #84dcf744)` on `macOS 15.8.2` arm64).

---

## Compiler & Runtime Compatibility

- **Verified Blood toolchain**: `blood 0.0.21 (#6a1e4800, store vintage #84dcf744)` (`BLOOD_TOOLCHAIN_AUTO=0 BLOOD_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1`)
- **Verified host environment**: `macOS 15.8.2 (24H232)` on Apple M3 Max (16 CPUs, 48.0 GiB RAM), `Python 3.13.1` (`python3 -I`), `Node.js v25.4.0`
- **`0.0.25`-compatible language rules enforced across `core/` and `cli/`**:
  - Top-of-file `namespace` (`namespace core`, `namespace cli`) and explicit `pub`/`priv` visibility on all items and struct fields.
  - Public accessor methods for cross-package reads (`ResponsePermit.request_seq`, `SessionLease.id`, `SessionLease.proto_version`, `SessionLease.seq`, `ProtocolError.message`, `JsonRpcErr.code`, `JsonRpcErr.http_status`, `JsonRpcErr.message`).
  - No user-defined types named `Self` or root primitives (`u8`..`u64`, `i8`..`i64`, `f32`, `f64`, `bool`, `str`).
  - No triangular pair loops (`for i in 0..n { for j in (i+1)..n { ... } }`, avoiding Blood `#4872` miscompile).
  - Release-compatible seeded property tests using `test "name" (seed: u64)` with `let t = std.tape.fresh(seed)` inside the body (identical across `--engine vm` and `--release`).
  - Strict `std.json.Cursor` single-pass validation, explicit `try { ... } catch` error boundaries around linear scopes (`ResponsePermit` / `SessionLease`), overflow-safe integer arithmetic (`checked_add`, `checked_mul`, `saturating_add`, `saturating_sub`), and zero `unsafe` in `core/` and `cli/`.
  - Zero use of Blood's unaudited cryptography or TLS packages (`std.crypto`, `pkg/tls`, `pkg/jwt`, `std.hash` BLAKE3, `std.SecureMap.new()`).

---

## Quickstart

Always pin offline, non-updating toolchain settings when running Blood locally:

```sh
export BLOOD_TOOLCHAIN_AUTO=0 BLOOD_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
```

### Build & Verify

```sh
make check         # blood --json check
make lint          # blood lint
make test          # blood test (unit + CLI Stdio.Capture/Env.Test suite)
make test-prop     # blood test --seeds 256 (VM and --release)
make negative      # 6 negative compiler fixtures (bench/verify_negative.py)
make build         # blood build cli.main --release --opt 3 -o cli/blood-mcp-http
make conformance   # 18/18 Streamable HTTP clauses across --session and live http_bridge.py
make test-bridge   # Loopback HTTP bridge + child SIGKILL crash isolation & respawn tests
make test-mcp      # 8 black-box stdio MCP acceptance suites
make bench         # 3 interleaved 500-request trials across 9 Blood/Python/Node runners
make recount       # Offline verification of bench/results/trial_*.csv + environment.json
make agensi-check  # Offline Agensi skill demo + example/verify round-trip
```

### Run the Loopback HTTP Bridge (`host/http_bridge.py`)

```sh
python3 -I host/http_bridge.py --host 127.0.0.1 --port 8765
```

- Binds loopback (`127.0.0.1` or `::1`) only and serves `/mcp` (`POST`, `GET`, `DELETE`) plus `/healthz` (`{"ok":true,"respawns":<count>}`).
- Enforces `1 MiB` (`1,048,576` byte) `Content-Length` bounds and `10s` subprocess read timeouts.
- Isolates Blood worker crashes/exits (`anomalyco/blood#960`): if `./cli/blood-mcp-http --session` dies or times out, `BloodWorker` cleans up the child, increments `respawns`, respawns a fresh worker, and returns a sanitized `503 Service Unavailable` for the interrupted call without crashing the HTTP server.

### Run the Blood CLI (`cli/blood-mcp-http`)

`cli/blood-mcp-http` reads bounded stdin (`MAX_INPUT_BYTES = 1,048,576`) and emits 1 compact JSON line per response:

- `validate`: `{"kind":"http"|"jsonrpc"|"schema", ...}` -> exit `0` (`ok:true`), `1` (validation rejected), or `2` (CLI/parse error).
- `dispatch`: `<HttpRequest>` or `{"config":<EngineConfig?>,"requests":[...]}` -> exit `0` (all `< 400` and no JSON-RPC error), `1` (HTTP `>= 400` or JSON-RPC error), or `2` (CLI/parse error).
- `conformance`: optional `{}` -> runs built-in `McpHttpEngine.run_self_conformance(0)` and exits `0` on pass.
- `--session`: persistent NDJSON loop supporting `http`, `validate_schema`, `validate_jsonrpc`, `notify`, `advance_task`, `reset`, and `conformance`.

### Run the Stdio MCP Bridge (`mcp_stdio.py`)

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -I mcp_stdio.py
```

Exposes 3 bounded tools (`additionalProperties: false`, zero path arguments): `mcp_http_validate`, `mcp_http_dispatch`, and `mcp_http_conformance`. Antigravity plugin configuration lives in `antigravity/blood-mcp-http/{plugin.json,mcp_config.json}`, the official MCP Registry manifest is in `server.json`, and the offline Agensi companion bundle is in `agensi/blood-mcp-http-skill-v0.1.0.zip`.

---

## Architecture & Least-Privilege Capability Containment

```text
blood-mcp-http/
├── workspace.blood                 # Toolchain "0.0.21", members ["core", "cli"]
├── core/                           # caps: [] — zero I/O, linear ResponsePermit/SessionLease, security, SSE, schema, tasks
├── cli/                            # caps: [.Stdio, .Env] — 1 MiB bounded stdin/stdout CLI & --session loop
├── host/http_bridge.py             # python3 -I loopback HTTP server + worker crash/timeout respawn
├── mcp_stdio.py                    # python3 -I stdio MCP wrapper (rate limit, strict JSON, 3 tools)
├── negative/                       # 6 negative compiler tests (bench/verify_negative.py)
├── bench/                          # conformance.py, tests, 500-req workload, Python/Node baselines, run_bench.py, recount.py
├── antigravity/blood-mcp-http/     # Antigravity plugin metadata & MCP config
└── agensi/                         # Offline Python 3.10+ skill bundle & verifier script
```

### Capability Boundary Rationale (`caps: []` vs `caps: [.Stdio, .Env]`)

- **`core/` declares `caps: []`**: Zero ambient or explicit capabilities. `core/` cannot touch filesystems, sockets, stdio, environment variables, clocks (timestamps arrive via `HttpRequest.now_ms`), randomness, databases, or FFI.
- **`cli/` declares `caps: [.Stdio, .Env]`**: In Blood `0.0.21`, `std.os.args()` and `std.sys.Env.Test` require `.Env`, while `.Fs`, `.Net`, `.Process`, `.Clock`, `.Random`, `.Db`, `.Tty`, `.Scheduler`, and `.Ffi` remain strictly withheld.
- **Outside Blood (`host/http_bridge.py`)**: TCP loopback socket binding (`127.0.0.1` / `::1`), TLS proxy integration, wall-clock `now_ms`, and worker subprocess crash recovery live in Python so Blood never invokes unaudited `pkg/tls` or `.Net`/`.Process` capabilities.

### Linear Type Invariants (`core/src/linear.blood`)

- **`ResponsePermit`**: Every inbound `HttpRequest` mints a linear `ResponsePermit` that MUST be consumed via `finish_json_response`, `finish_sse_response` / `finish_sse_response_with_scratch`, or `finish_empty_response`. Dropping a permit (`linear_not_consumed`) or answering twice (`use_after_move`) fails compilation.
- **`SessionLease`**: Active session dispatch checks out a linear `SessionLease` that MUST be either committed back (`commit_session_lease`) or terminated (`terminate_session_lease`).

Verified continuously by `python3 -I bench/verify_negative.py` (`6/6` compiler rejections):
1. `negative/linear_permit_skipped.txt` -> `linear_not_consumed`
2. `negative/linear_lease_double_use.txt` -> `use_after_move`
3. `negative/cli_fs_escape.txt` -> `service_wiring`
4. `negative/core_stdio_escape.txt` -> `service_wiring`
5. `negative/immutable_borrow_mut.txt` -> `cannot_mutate_immutable_borrow`
6. `negative/unhandled_protocol_error.txt` -> `unhandled_failure`

---

## Protocol Conformance Summary (`18/18` Clauses)

`python3 -I bench/conformance.py` verifies `18/18` clauses (`9` against `./cli/blood-mcp-http --session` + `9` against live loopback `host/http_bridge.py`) across `2025-03-26`, `2025-06-18`, `2025-11-25`, and `2026-07-28`:

| Area | Enforced Behavior |
|---|---|
| Transport & Framing | `/mcp` only (`404`), `GET`/`POST`/`DELETE` only (`405` + `Allow`), `Content-Length` match & `1 MiB` cap (`400`/`413`), `Content-Type: application/json` (`415`), `Accept` `q=0` / `*/*` rejection (`406`) |
| DNS Rebinding & CSRF | Authority-only `Host` (`403`), `Origin` loopback allowlist (`403` on evil, `null`, userinfo, path, or mismatched port) |
| Version Negotiation & Batching | `2025-03-26` allows JSON-RPC batches & omitted `MCP-Protocol-Version`; `>= 2025-06-18` requires matching `MCP-Protocol-Version` (`400`) and rejects batches (`400` / `-32600`) |
| Session & Rate Limits | `Mcp-Session-Id` minting on `initialize`, `DELETE /mcp` `204` + reuse `404`, per-session sliding window `429` + `Retry-After` |
| SSE & Subscriptions | `id:`/`event:`/`data:` framing, `GET /mcp` `Last-Event-ID` replay (invalid/foreign -> `400`), `2026-07-28` `subscriptions/listen` SSE stream + filtered notifications + `subscriptions/unsubscribe` |
| Tasks & `input_required` | `submitted -> working -> input_required -> completed|failed|cancelled`, terminal lock-in (`-32602`), `task_support` enforcement, cross-session isolation, `tasks/result` allowed in `2025-11-25` and `-32601` in `2026-07-28` |
| Strict JSON & Schema | Duplicate-key rejection (including `\uXXXX` escapes) & `NaN`/`Infinity` (`400` / `-32700`), `202` on notifications, JSON Schema subset (`type`, `required`, `properties`, `additionalProperties`, `enum`, UTF-8 scalar `minLength`/`maxLength`, `minimum`/`maximum`, `items`) |

---

## Optimization & 500-Request Benchmark Results

### Optimization Summary (`bench/optimization_notes.md`)

1. **Opt 1 (Zero-Alloc Scanning & Single-Pass Parsing)**: Switched `cli.blood` `--session` newline scanning to SIMD `std.bytes.find_byte(..., 10u8)` with zero-copy complete-line slices, replaced temporary string/`Vec` allocations in `http_security.blood` with zero-alloc byte-range scanning + `req.body.len()`, and fused `parse_jsonrpc_payload` (`json_guard.blood`) to `probe.next_doc()` + `f.key_eq` bitmask checks.
2. **Opt 2 (Reusable Scratch Buffer & In-Place Session Fast Path)**: Added a reusable `std.bytes.Bytes` scratch buffer across `engine.blood`, `sse.blood` (with SIMD `find_byte`), and `linear.blood`, added `validate_schema_prevalidated_str` in `schema.blood`, switched `cli.blood` `--session` HTTP responses to zero-alloc `write_session_http_response` + single-pass `parse_session_command`, and added an in-place `Map.with_value_mut` fast path in `engine.blood`.

| Runner | Metric | Before | After Opt 1 | After Opt 2 (Final) | Delta |
|---|---|---:|---:|---:|---:|
| `blood_session` | Median p50 | `0.0230 ms` | `0.0209 ms` | `0.0209 ms` | **-9.1%** |
| `blood_session` | p95 / p99 | `0.0393` / `0.0517 ms` | `0.0357` / `0.0529 ms` | `0.0332` / `0.0471 ms` | **-15.5% / -8.9%** |
| `blood_session` | Throughput | `40,237.1 req/s` | `44,038.5 req/s` | `44,960.7 req/s` | **+11.7% throughput** |
| `blood_http_bridge` | Median p50 | `0.1343 ms` | `0.1268 ms` | `0.1207 ms` | **-10.1%** |
| `blood_http_bridge` | Throughput | `7,080.8 req/s` | `7,454.9 req/s` | `7,756.0 req/s` | **+9.5% throughput** |

### Head-to-Head 3-Trial Interleaved Summary (`python3 -I bench/recount.py`)

Workload: 500 synthetic MCP Streamable HTTP requests (`bench/fixtures/requests_500.jsonl`: 250 clean + 250 adversarial), 3 fresh interleaved trials, 5 warmup items per runner on Apple M3 Max / macOS 15.8.2 (`blood 0.0.21`, `Python 3.13.1`, `Node.js v25.4.0`):

| Runner | Mean (ms) | Median p50 (ms) | p95 (ms) | p99 (ms) | Total (ms) | Req/sec |
|---|---:|---:|---:|---:|---:|---:|
| `blood_session` | `0.0222` | `0.0209` | `0.0332` | `0.0471` | `11.12` | `44,960.7` |
| `blood_oneshot` | `2.1913` | `2.1305` | `2.7201` | `3.0036` | `1,095.63` | `456.4` |
| `blood_http_bridge` | `0.1289` | `0.1207` | `0.1916` | `0.2222` | `64.47` | `7,756.0` |
| `python_session` | `0.0623` | `0.0603` | `0.0838` | `0.1069` | `31.17` | `16,043.1` |
| `python_oneshot` | `57.0554` | `53.1605` | `63.1151` | `74.3042` | `28,527.70` | `17.5` |
| `python_http` | `0.1198` | `0.1130` | `0.1757` | `0.2122` | `59.88` | `8,350.1` |
| `node_session` | `0.0552` | `0.0508` | `0.0831` | `0.1422` | `27.58` | `18,132.1` |
| `node_oneshot` | `83.4327` | `82.8616` | `90.4084` | `94.5860` | `41,716.35` | `12.0` |
| `node_http` | `0.0958` | `0.0824` | `0.1645` | `0.2528` | `47.89` | `10,439.7` |

- **Blood Speedups**:
  - `session`: **2.80x** req/s vs Python (**2.88x** p50), **2.48x** req/s vs Node (**2.43x** p50)
  - `oneshot`: **26.04x** req/s vs Python (**24.95x** p50), **38.08x** req/s vs Node (**38.89x** p50)
  - `http`: **0.93x** req/s vs Python (**0.94x** p50), **0.74x** req/s vs Node (**0.68x** p50) (due to the extra Python `http_bridge.py` -> Blood pipe IPC hop isolating `caps: []` Blood from `.Net`/`.Fs`)
- **Within-runner determinism (all 3 trials)**: `4500/4500` (`100.00%`)
- **Cross-runtime parity (Blood==Py==Node session/oneshot + `blood_http_bridge`/`python_http`)**: `500/500` (`100.00%`)
- **Cross-runtime accept/reject parity (all 9 runners)**: `500/500` (`100.00%`); exact status+hash across all 9 is `491/500` (`98.20%`) because Node.js v25 `llhttp` rejects HTTP/1.1 requests missing `Host` with `400 Bad Request` before `baseline.mjs` runs, whereas Blood and Python return `403 Forbidden`.
- **Adversarial catch rate (all 9 runners)**: `750/750` (`100.00%`) rejected (`750/750` exact status on 8/9 runners; `723/750` exact status + `27/750` `400` parser rejection on `node_http`).
- **Clean false-rejection rate (all 9 runners)**: `0/750` (`0.00%`).

---

## What This Does Not Prove

- **Loopback HTTP only / no built-in TLS**: `host/http_bridge.py` binds plain HTTP on `127.0.0.1` / `::1` only. Blood's unaudited `pkg/tls` is intentionally unused; non-loopback or production deployments must terminate TLS and authenticate callers in a reverse proxy in front of the bridge.
- **Pre-alpha `0.0.21` compiler & static `0.0.25` idioms**: Compiled and tested on `blood 0.0.21 (#6a1e4800, store vintage #84dcf744)`. `0.0.25` compatibility is enforced via static language idioms, not compiled against a `0.0.25` Blood compiler binary.
- **Simulated in-memory handlers**: Built-in tools (`echo_validated`, `approval_task`) and task/subscription stores are deterministic in-memory simulations; this does not benchmark arbitrary stateful backend plugins or external database I/O.
- **Single-host synthetic microbenchmark**: The 500-request fixture (`bench/fixtures/requests_500.jsonl`) is deterministically generated on one machine (`Apple M3 Max`, `macOS 15.8.2`) and does not prove WAN throughput, multi-tenant scaling, or protection against OS-level resource exhaustion outside the `1 MiB` payload and `1,024` session caps.
- **Unverified Python host wrapper**: Blood's `caps: []` and linear-type guarantees apply inside `core/` (and `caps: [.Stdio, .Env]` inside `cli/`). `host/http_bridge.py` and `mcp_stdio.py` are stdlib-only `python3 -I` wrappers tested via integration/black-box suites, not formally verified.

---

## License

Dual-licensed under **MIT OR Apache-2.0** ([`LICENSE-MIT`](LICENSE-MIT), [`LICENSE-APACHE`](LICENSE-APACHE)).
