# Ecosystem Listings & Submission Copy (`blood-mcp-http`)

> **Ready-to-submit local drafts only.** Do **NOT** publish, open PRs, push to remote registries, or post to forums/Discord from automated or local build runs. Verify any benchmark figures against `python3 -I bench/recount.py` and `bench/optimization_notes.md` on the target hardware (`blood 0.0.21 (#6a1e4800, store vintage #84dcf744)`) before manual submission.

---

## 1. `hashgraph-online/awesome-blood`

*Format: single alphabetical line, HTTPS URL, explicit pre-alpha status.*

```markdown
- [blood-mcp-http](https://github.com/lestercrafton/blood-mcp-http) - Zero-capability MCP Streamable HTTP (`2025-03-26` through `2026-07-28`) protocol engine, linear `SessionLease`/`ResponsePermit` state machine, and loopback host bridge in Blood (pre-alpha, tested on Blood `0.0.21`).
```

---

## 2. `ExtraBinoss/awesome-blood`

```markdown
### Developer Tools, Protocols & MCP

- **[blood-mcp-http](https://github.com/lestercrafton/blood-mcp-http)** — Sans-I/O MCP Streamable HTTP protocol engine (`2025-03-26`, `2025-06-18`, `2025-11-25`, `2026-07-28`) written in Blood with linear `ResponsePermit` and `SessionLease` invariants, strict `std.json.Cursor` JSON-RPC 2.0 validation, lightweight JSON Schema enforcement, SSE `Last-Event-ID` replay, `subscriptions/listen`, and `io.modelcontextprotocol/tasks` lifecycle. Splits zero-capability `core/` (`caps: []`) from bounded `cli/` (`caps: [.Stdio, .Env]`), fronted by a loopback-only Python bridge (`host/http_bridge.py`) and stdio MCP server (`mcp_stdio.py`). Pre-alpha; verified on `blood 0.0.21`.
```

---

## 3. `neiii/awesome-blood` (`projects.json`)

```json
{
  "name": "blood-mcp-http",
  "description": "Zero-capability MCP Streamable HTTP (2025-03-26 through 2026-07-28) protocol engine and linear-typed session server with a persistent --session loop, loopback HTTP bridge, and stdio MCP wrapper (pre-alpha, tested on blood 0.0.21).",
  "url": "https://github.com/lestercrafton/blood-mcp-http",
  "category": "Protocols & AI Tooling",
  "license": "MIT OR Apache-2.0",
  "blood_version": "0.0.21",
  "status": "pre-alpha",
  "tags": ["mcp", "streamable-http", "sse", "json-rpc", "linear-types", "capabilities", "sans-io"]
}
```

---

## 4. `build-on-blood/awesome-blood`

```markdown
- [blood-mcp-http](https://github.com/lestercrafton/blood-mcp-http) — MCP Streamable HTTP (`2025-03-26` to `2026-07-28`) protocol engine built in Blood `0.0.21` (with `0.0.25`-compatible idioms). Separates a zero-capability `core/` (`caps: []`) from a bounded stdin/stdout `cli/` (`caps: [.Stdio, .Env]`), enforces single-response and session-lifecycle invariants with linear types (`ResponsePermit`, `SessionLease`), and pairs with a `python3 -I` loopback HTTP bridge and stdio MCP server. Pre-alpha.
```

---

## 5. `TensorBlock/awesome-mcp-servers`

```markdown
- [blood-mcp-http](https://github.com/lestercrafton/blood-mcp-http) 🔌 🏠 — Offline MCP Streamable HTTP validator, simulator, and conformance server (`mcp_http_validate`, `mcp_http_dispatch`, `mcp_http_conformance`). Runs via `python3 -I mcp_stdio.py` over a persistent least-privilege Blood `0.0.21` binary (`caps: [.Stdio, .Env]`, zero `.Fs`/`.Net`/`.Process`), or via loopback-only `python3 -I host/http_bridge.py` (`127.0.0.1`), enforcing Origin/Host checks, `MCP-Protocol-Version`, duplicate-key/`NaN` rejection, and `1 MiB` payload caps.
```

---

## 6. `punkpeye/awesome-remote-mcp-servers`

```markdown
- [blood-mcp-http](https://github.com/lestercrafton/blood-mcp-http) *(self-hosted loopback / behind your TLS reverse proxy)* — Spec-strict MCP Streamable HTTP (`2025-03-26` through `2026-07-28`) protocol engine with `POST`/`GET`/`DELETE /mcp`, `Mcp-Session-Id`, `Last-Event-ID` SSE replay, `subscriptions/listen`, and `io.modelcontextprotocol/tasks`. Designed so the Blood core (`caps: []`) never touches sockets or TLS: terminate TLS in your reverse proxy or run `host/http_bridge.py` on `127.0.0.1`. Pre-alpha; MIT OR Apache-2.0.
```

*Honest note for submission*: `blood-mcp-http` does **not** run a public hosted endpoint and does not terminate TLS itself; clarify that it is a self-hosted loopback server intended to sit behind TLS termination in production.

---

## 7. Official MCP Registry (`server.json` & `mcp-publisher` steps)

### `server.json` Summary

- **Schema**: `https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json`
- **Name**: `io.github.lestercrafton/blood-mcp-http`
- **Title**: `Blood MCP HTTP`
- **Description (87 chars, `< 100` char limit)**: `Zero-capability MCP Streamable HTTP protocol engine and linear session server in Blood.`
- **Version**: `0.1.0`
- **Repository**: `https://github.com/lestercrafton/blood-mcp-http` (`source: "github"`)

### Manual `mcp-publisher` CLI Steps (Do NOT run automatically)

1. Push the tagged release (`v0.1.0`) to `https://github.com/lestercrafton/blood-mcp-http` with build instructions (`make build` on `blood 0.0.21`) or release artifacts.
2. Authenticate namespace ownership:
   ```sh
   mcp-publisher login github
   ```
3. Validate `server.json` against the official schema:
   ```sh
   mcp-publisher validate
   ```
4. Publish only after manual review:
   ```sh
   mcp-publisher publish
   ```

---

## 8. Agensi Submission (`agensi/blood-mcp-http-skill-v0.1.0.zip`)

**Title**: `blood-mcp-http-check`

**Short Description**:
Verify MCP Streamable HTTP (`2025-03-26` through `2026-07-28`) requests, Origin/Host/Accept/Content-Type security headers, strict JSON-RPC 2.0 payloads, `io.modelcontextprotocol/tasks` transitions, and JSON Schema arguments offline without network calls.

**Submission Summary**:
- **Bundle**: `agensi/blood-mcp-http-skill-v0.1.0.zip` (`blood-mcp-http-check/SKILL.md` + `blood-mcp-http-check/scripts/mcp_http_verify.py`).
- **Execution**: Zero-dependency Python 3.10+ standard library, runs under `python3 -I` (`demo`, `example`, `verify`) with zero network calls, zero credentials, and a `1 MiB` input cap.
- **Checks**: `/mcp` path & method checks (`404`/`405`), loopback `Host` & `Origin` validation (`403`), `Content-Type` (`415`), `Accept` `q=0` / `*/*` rejection (`406`), version-aware `MCP-Protocol-Version` & batching (`2025-03-26` vs `>= 2025-06-18`), duplicate-key (including `\uXXXX` escapes) & `NaN`/`Infinity` rejection (`-32700`), JSON Schema subset validation (`-32602`), and `tasks` state machine / cross-session isolation checks.
- **Honest scope**: Offline synthetic fixture verifier only; it is not the compiled Blood `0.0.21` binary and does not bind sockets, terminate TLS, or prove remote peer identity.

---

## 9. `anomalyco/blood#7680` Comment (Protocol / Capability / Linear Types Data Point)

```markdown
Sharing a concrete protocol-server implementation built on `blood 0.0.21 (#6a1e4800, store vintage #84dcf744)` (macOS arm64, `BLOOD_TOOLCHAIN_AUTO=0 BLOOD_OFFLINE=1`): [`blood-mcp-http`](https://github.com/lestercrafton/blood-mcp-http), a sans-I/O MCP Streamable HTTP (`2025-03-26` through `2026-07-28`) protocol engine.

What worked cleanly on `0.0.21`:
- **Zero-capability protocol core + bounded stdio CLI**: `core/` declares `caps: []` (zero I/O, zero `std.crypto`, zero `std.sys.Random`) and `cli/` declares `caps: [.Stdio, .Env]`, withholding `.Fs`, `.Net`, `.Process`, `.Clock`, `.Random`, `.Db`, and `.Ffi`. Network binding (`127.0.0.1` loopback) and subprocess crash/timeout isolation live in `host/http_bridge.py`.
- **Linear response & session-lease invariants**: `ResponsePermit` and `SessionLease` are `linear` structs (`core/src/linear.blood`), enforcing at compile time that every inbound `HttpRequest` produces exactly one `HttpResponse` and every checked-out session lease is explicitly committed or terminated.
- **Strict `std.json.Cursor` validation + lightweight JSON Schema**: `core/src/json_guard.blood` and `core/src/schema.blood` enforce RFC 8259 duplicate-key rejection (including `\uXXXX` escapes), `NaN`/`Infinity` rejection, and JSON Schema argument validation without external dependencies.
- **Offline verification & negative compiler fixtures**:
```sh
export BLOOD_TOOLCHAIN_AUTO=0 BLOOD_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
make check lint test test-prop negative conformance test-bridge test-mcp agensi-check
```
The 6 fixtures in `negative/*.txt` confirm `blood --json check` rejects `linear_not_consumed`, `use_after_move`, `service_wiring` (`.Fs` in CLI and `.Stdio` in core), `cannot_mutate_immutable_borrow`, and `unhandled_failure`.

One compiler/stdlib note on `0.0.21`: functions holding live linear values (`ResponsePermit` / `SessionLease`) cannot propagate `?` across that scope (`linear_not_consumed`), so fallible helpers inside `handle_http` are wrapped in explicit `try { ... } catch` blocks that consume the linear value on every branch.
```

---

## 10. Discord (`#blood-lang`)

```text
Built `blood-mcp-http` (MIT OR Apache-2.0, pre-alpha on `blood 0.0.21`) — a sans-I/O MCP Streamable HTTP (`2025-03-26` through `2026-07-28`) protocol engine and linear session server in Blood!

Highlights:
- `core/` (`caps: []`): linear `ResponsePermit` & `SessionLease` (compile-time proof that every HTTP request gets exactly one response and terminated sessions can't be reused), strict `std.json.Cursor` JSON-RPC 2.0 guard, JSON Schema validator subset, `Origin`/`Host`/`Accept`/`Content-Type`/`MCP-Protocol-Version` checks, SSE `Last-Event-ID` replay, `subscriptions/listen`, and `io.modelcontextprotocol/tasks`.
- `cli/` (`caps: [.Stdio, .Env]`): no `.Fs`/`.Net`/`.Process`/`.Ffi`, 1 MiB bounded stdin, persistent `--session` NDJSON loop, plus `Stdio.Capture` + `Env.Test` tests and 6 negative compiler fixtures.
- `host/http_bridge.py` + `mcp_stdio.py`: `python3 -I` loopback HTTP bridge (with subprocess crash/timeout isolation & respawn) and stdio MCP bridge.
- 500-request synthetic workload (`bench/fixtures/requests_500.jsonl`, 250 clean + 250 adversarial) comparing `blood` vs `python` vs `node` across session, oneshot, and HTTP modes (run `make bench && make recount` locally to view trial CSVs in `bench/results/`).

Repo: https://github.com/lestercrafton/blood-mcp-http (would love feedback on the `ResponsePermit`/`SessionLease` linear pattern and `0.0.25`-idiom style!)
```

---

## 11. Show HN Draft

**Title**: Show HN: Blood-MCP-HTTP – Zero-capability MCP Streamable HTTP engine in Blood (`0.0.21`)

**Body**:
```text
Hi HN,

I built `blood-mcp-http` (MIT OR Apache-2.0, pre-alpha), a sans-I/O Model Context Protocol (MCP) Streamable HTTP engine covering all four protocol revisions (`2025-03-26`, `2025-06-18`, `2025-11-25`, and `2026-07-28`), written in Anomaly's Blood language (`blood 0.0.21`, using `0.0.25`-compatible idioms).

Why put an HTTP protocol state machine in Blood with zero network capabilities?
MCP Streamable HTTP has subtle, security-critical invariants: DNS-rebinding (`Host`/`Origin` checks), `Accept` negotiation, version-dependent JSON-RPC batching (`2025-03-26` allows batches; `>= 2025-06-18` forbids them), duplicate JSON keys (including `\uXXXX` escapes), schema-validated tool arguments, SSE `Last-Event-ID` replay, and `io.modelcontextprotocol/tasks` terminal state lock-in.

Architecture:
- `core/` (`caps: []`, zero capabilities): cannot touch files, sockets, clocks, or FFI. Every inbound `HttpRequest` mints a linear `ResponsePermit` that must be consumed to return an `HttpResponse`, and active sessions yield a linear `SessionLease` that must be explicitly committed or terminated. Six negative compiler tests (`negative/*.txt`) verify `blood --json check` rejects skipped permits (`linear_not_consumed`), double-used leases (`use_after_move`), and capability escapes (`service_wiring`).
- `cli/` (`caps: [.Stdio, .Env]`): 1 MiB-bounded stdin/stdout binary with `validate`, `dispatch`, `conformance`, and a persistent `--session` NDJSON loop.
- `host/http_bridge.py`: a stdlib-only `python3 -I` loopback HTTP server (`127.0.0.1`) that forwards `/mcp` traffic to `./cli/blood-mcp-http --session` with `10s` timeouts and automatic worker crash isolation/respawn.
- `mcp_stdio.py`: a stdlib-only `python3 -I` stdio MCP wrapper exposing `mcp_http_validate`, `mcp_http_dispatch`, and `mcp_http_conformance`.

Head-to-head benchmark (`500` synthetic MCP Streamable HTTP requests — 250 clean + 250 adversarial probes — across 3 interleaved trials on Apple M3 Max / macOS 15.8.2 comparing `blood 0.0.21 --release --opt 3`, `Python 3.13.1`, and `Node.js v25.4.0`):
- `blood_session`: `0.0209 ms` median (`0.0332 ms` p95, `0.0471 ms` p99, `11.12 ms` total, `44,960.7 req/s`) — **2.80x** req/s vs `python_session` (`16,043.1 req/s`, `0.0603 ms`) and **2.48x** req/s vs `node_session` (`18,132.1 req/s`, `0.0508 ms`).
- `blood_oneshot`: `2.1305 ms` median (`456.4 req/s`) — **26.04x** vs `python_oneshot` (`17.5 req/s`) and **38.08x** vs `node_oneshot` (`12.0 req/s`).
- `blood_http_bridge`: `0.1207 ms` median (`7,756.0 req/s`, `0.93x` vs `python_http`, `0.74x` vs `node_http` due to the Python-to-Blood pipe IPC hop isolating `caps: []` Blood from `.Net`/`.Fs`).
- `4500/4500` (`100.00%`) within-runner determinism, `500/500` (`100.00%`) Blood/Python/Node session+oneshot parity, `750/750` (`100.00%`) adversarial rejection, `0/750` (`0.00%`) clean false rejection.

What this does not prove:
- Blood `0.0.21` is pre-alpha software, and `host/http_bridge.py` terminates plain HTTP on loopback only (production deployments still need TLS termination in front of it).
- All 500 benchmark requests and conformance fixtures are synthetic local workloads, not third-party production traffic or cryptographic attestation.

Repo: https://github.com/lestercrafton/blood-mcp-http
```

---

## 12. Lobsters Draft

**Title**: `blood-mcp-http`: Capability-isolated, linear-typed MCP Streamable HTTP in Blood

**Body / Comment**:
```text
Built `blood-mcp-http` (MIT OR Apache-2.0, pre-alpha on `blood 0.0.21`) as a concrete test of Blood's capability sets and linear types on a stateful protocol engine: MCP Streamable HTTP (`2025-03-26`, `2025-06-18`, `2025-11-25`, `2026-07-28`).

Design notes:
1. **Sans-I/O capability containment**: `core/` declares `caps: []` (zero I/O, zero `std.crypto`, zero `std.sys.Random`). `cli/` declares `caps: [.Stdio, .Env]`, omitting `.Fs`, `.Net`, `.Process`, `.Clock`, `.Random`, `.Db`, and `.Ffi`. All socket I/O and worker crash/timeout recovery live in a loopback Python shim (`host/http_bridge.py`).
2. **Linear protocol invariants**: `ResponsePermit` guarantees every `HttpRequest` produces exactly one `HttpResponse`, and `SessionLease` guarantees checked-out sessions are committed or terminated (`core/src/linear.blood`). Verified at check time via 6 negative compiler fixtures (`python3 -I bench/verify_negative.py`).
3. **Strict `std.json.Cursor` validation**: Rejects duplicate keys (including `\uXXXX` escapes), `NaN`/`Infinity`, trailing tokens, unknown JSON-RPC fields, fractional IDs, and schema violations (`type`, `required`, `properties`, `additionalProperties`, `enum`, `minLength`/`maxLength`, `minimum`/`maximum`, `items`).
4. **Protocol coverage & parity**: Implements `POST`/`GET`/`DELETE /mcp`, strict `Origin`/`Host` authority parsing, `Accept` `q=0` handling, version-aware `MCP-Protocol-Version` and batching rules, `Last-Event-ID` SSE replay, `subscriptions/listen`, and `io.modelcontextprotocol/tasks` (`submitted -> working -> input_required -> completed|failed|cancelled`), with head-to-head Python and Node.js baselines on a 500-request workload (`bench/fixtures/requests_500.jsonl`).

Head-to-head results (Apple M3 Max, macOS 15.8.2, 3 interleaved trials x 500 synthetic requests, `blood 0.0.21 --release --opt 3` vs `Python 3.13.1` vs `Node.js v25.4.0` via `python3 -I bench/recount.py`):
- `blood_session`: `0.0209 ms` p50 (`44,960.7 req/s`, **2.80x** Python `16,043.1 req/s`, **2.48x** Node `18,132.1 req/s`)
- `blood_oneshot`: `2.1305 ms` p50 (`456.4 req/s`, **26.04x** Python `17.5 req/s`, **38.08x** Node `12.0 req/s`)
- `blood_http_bridge`: `0.1207 ms` p50 (`7,756.0 req/s`, `0.93x` Python HTTP, `0.74x` Node HTTP due to IPC hop isolating `caps: []` Blood)
- Determinism & parity: `4500/4500` (`100.00%`) within-runner determinism, `500/500` (`100.00%`) Blood/Python/Node session+oneshot parity, `750/750` (`100.00%`) adversarial catch, `0/750` (`0.00%`) clean false rejection.

Limitations: pre-alpha compiler (`0.0.21`), loopback-only HTTP bridge without built-in TLS, synthetic workloads, `1 MiB` payload bound, and no live external service attestation.

Repo: https://github.com/lestercrafton/blood-mcp-http
```
