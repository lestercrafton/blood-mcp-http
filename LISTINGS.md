# Ecosystem Listings & Submission Copy (`blood-mcp-http v0.2.0`)

> **Live GitHub submissions** are tracked directly on GitHub; **manual-login venues** (Official MCP Registry, Agensi, Glama/mcp.so/Smithery, `punkpeye/awesome-remote-mcp-servers`, Discord, Show HN, Lobsters) are ready-to-paste below. All numbers match `python3 -I bench/recount.py` and `python3 -I bench/recount_accepted.py` on `blood 0.0.21 (#6a1e4800, store vintage #84dcf744)` (Apple M3 Max, macOS 15.8.2).

---

## 1. `hashgraph-online/awesome-blood` (Open PR `#244`)

```markdown
- [blood-mcp-http](https://github.com/lestercrafton/blood-mcp-http) - Zero-capability MCP Streamable HTTP (`2025-03-26` to `2026-07-28`, stateful & stateless `server/discover`) protocol engine, linear `SessionLease`/`ResponsePermit` state machine, Draft 2020-12 schema subset (`389/389`), and crash-isolated loopback bridge in Blood (v0.2.0, pre-alpha, tested on Blood `0.0.21`, no built-in TLS).
```

---

## 2. `ExtraBinoss/awesome-blood` (Open Issue `#108`)

```markdown
- **[blood-mcp-http](https://github.com/lestercrafton/blood-mcp-http)** (`v0.2.0`) — Sans-I/O MCP Streamable HTTP protocol engine (`2025-03-26` through `2026-07-28`, including stateless `server/discover`, SEP-2243 `Mcp-Method`/`Mcp-Name`, and `io.modelcontextprotocol/tasks`) written in Blood with linear `ResponsePermit`/`SessionLease` invariants, single-pass strict `std.json.Cursor` validation (`340/340` `nst/JSONTestSuite` parity, `0` crashes), and `389/389` Draft 2020-12 JSON-Schema-Test-Suite subset pass. Benchmarks vs `@modelcontextprotocol/sdk@1.32.3`: `1.61x` lower p50 latency, `1.74x` req/s, and `3.36x` less RSS (`25.78 MB` vs `86.53 MB`). Pre-alpha; verified on `blood 0.0.21`.
```

---

## 3. `neiii/awesome-blood` (`projects.json`, Open PR `#111`)

```json
{
  "name": "blood-mcp-http",
  "category": "Programs",
  "subcategory": "Developer Tools",
  "url": "https://github.com/lestercrafton/blood-mcp-http",
  "description": "Sans-I/O MCP (2025-03-26 to 2026-07-28, stateful & stateless server/discover) Streamable HTTP engine, linear SessionLease/ResponsePermit core, Draft 2020-12 schema subset (389/389), 340/340 JTS parity, and crash-isolated loopback bridge beating @modelcontextprotocol/sdk@1.32.3 by 1.61x p50 and 3.36x lower RSS (v0.2.0, pre-alpha, Blood 0.0.21, loopback-only without TLS)."
}
```

---

## 4. `build-on-blood/awesome-blood` (Open PR `#43`)

```markdown
- [lestercrafton/blood-mcp-http](https://github.com/lestercrafton/blood-mcp-http) - Zero-capability MCP Streamable HTTP (`2025-03-26` to `2026-07-28`, stateful & stateless `server/discover`) engine in Blood (`v0.2.0`, pre-alpha on `0.0.21`, loopback-only without TLS). `389/389` Draft 2020-12 schema suite, `340/340` `JSONTestSuite` parity, `13/13` official `2025-11-25` MCP conformance, and `1.61x` faster / `3.36x` lower RSS than `@modelcontextprotocol/sdk@1.32.3`.
```

---

## 5. `TensorBlock/awesome-mcp-servers` (`#13262` Already Merged) & `punkpeye/awesome-remote-mcp-servers`

```markdown
- [blood-mcp-http](https://github.com/lestercrafton/blood-mcp-http) *(self-hosted loopback / behind your TLS reverse proxy)* — Spec-strict MCP Streamable HTTP (`2025-03-26` through `2026-07-28`, stateful & stateless `server/discover`) engine with linear `ResponsePermit`/`SessionLease` invariants, SEP-2243 `Mcp-Method`/`Mcp-Name`, `Last-Event-ID` SSE replay, `subscriptions/listen`, and `io.modelcontextprotocol/tasks`. `v0.2.0` hits `389/389` Draft 2020-12 schema subset, `340/340` `nst/JSONTestSuite` parity, `13/13` official `2025-11-25` MCP conformance, and `1.61x` lower p50 / `3.36x` lower RSS vs `@modelcontextprotocol/sdk@1.32.3`. Pre-alpha; MIT OR Apache-2.0.
```

---

## 6. Official MCP Registry (`server.json` & `mcp-publisher` — Manual Login)

- **Name**: `io.github.lestercrafton/blood-mcp-http`
- **Title**: `Blood MCP HTTP`
- **Description (87 chars, `< 100` char limit)**: `Zero-capability MCP Streamable HTTP protocol engine and linear session server in Blood.`
- **Version**: `0.2.0`
- **Repository**: `https://github.com/lestercrafton/blood-mcp-http` (`source: "github"`)

```sh
mcp-publisher login github
mcp-publisher validate
mcp-publisher publish
```

---

## 7. Agensi Upload (`agensi/blood-mcp-http-skill-v0.2.0.zip` — Manual Upload)

**Title**: `blood-mcp-http-check` (`v0.2.0`)

**Short Description**:
Verify MCP Streamable HTTP (`2025-03-26` through `2026-07-28`) requests, Origin/Host/Accept/Content-Type security headers, strict JSON-RPC 2.0 payloads, `io.modelcontextprotocol/tasks` transitions, and Draft 2020-12 JSON Schema subset offline (`python3 -I`).

**Highlights (`v0.2.0`)**:
- `389/389` (`100.00%`) `json-schema-org/JSON-Schema-Test-Suite` Draft 2020-12 pass & Blood==Skill parity.
- `340/340` (`100.00%`) `nst/JSONTestSuite` parity with Blood, `http_bridge.py`, and `mcp_stdio.py` (`0` crashes after catching `RecursionError`).

---

## 8. Discord (`#blood-lang` — Ready to Paste)

```text
Shipped `blood-mcp-http v0.2.0` (MIT OR Apache-2.0, pre-alpha on `blood 0.0.21`)!

Driven by running 4 accepted external suites:
- **`@modelcontextprotocol/conformance@0.2.0`**: **13/13** on `2025-11-25`, **43/50** on `2026-07-28` (`dns-rebinding-protection` 2/2, `tools-list` 4/4, `http-header-validation` 13/14, `server-stateless` 24/24 testable checks). Added stateless `server/discover`, SEP-2243 `Mcp-Method`/`Mcp-Name`, `-32022` `UnsupportedProtocolVersionError`, and `ListToolsResult` cache fields.
- **`json-schema-org/JSON-Schema-Test-Suite` (Draft 2020-12)**: **389/389 (100.00%)** Blood & Skill parity (caught & fixed a real `"const": null` bug in `schema.blood`!).
- **`nst/JSONTestSuite` (340 vectors)**: **340/340** Blood==Bridge==MCP==Skill parity, **0 crashes** (caught & fixed Python `RecursionError` DoS in all 4 Python parsers!).
- **Live HTTP vs `@modelcontextprotocol/sdk@1.32.3`**: `blood_session` **0.0182 ms p50 (47,864.5 req/s, 2.14 MB RSS)** · `blood_http_bridge` **0.1595 ms p50 (6,057.7 req/s, 25.78 MB RSS)** — **1.61x faster p50, 1.74x req/s, and 3.36x less RAM** than `@modelcontextprotocol/sdk@1.32.3` (0.2561 ms, 3,473.1 req/s, 86.53 MB RSS).
- **500-req synthetic suite**: `blood_session` **0.0196 ms p50 (47,708.4 req/s)** — **2.82x Python / 2.82x Node**, `blood_http_bridge` **0.1166 ms p50 (8,289.0 req/s)**, `blood_oneshot` **1.9156 ms (24.43x Py / 41.18x Node)**.

Release: https://github.com/lestercrafton/blood-mcp-http/releases/tag/v0.2.0
```

---

## 9. Show HN Draft (Ready to Paste)

**Title**: Show HN: Blood-MCP-HTTP v0.2 – Zero-capability MCP Streamable HTTP engine in Blood

```text
Hi HN,

I upgraded `blood-mcp-http` to `v0.2.0` (MIT OR Apache-2.0, pre-alpha on Anomaly's Blood `0.0.21`) after testing it against 4 accepted external suites and documenting the top 5 commercial deployment patterns in the README.

What the external suites caught and proved:
1. `@modelcontextprotocol/conformance@0.2.0`: 13/13 on `2025-11-25`, 43/50 on `2026-07-28` (`tools-list` 4/4, `dns-rebinding-protection` 2/2, `http-header-validation` 13/14, `server-stateless` 24/24 testable checks).
2. `json-schema-org/JSON-Schema-Test-Suite` (Draft 2020-12): 389/389 (100.00%) pass & parity across Blood and the offline Python skill (caught & fixed a real `"const": null` bug where `opt_field` treated explicit `null` as absent).
3. `nst/JSONTestSuite` (340 vectors): 340/340 Blood==Bridge==MCP==Skill parity, 0 crashes (caught & fixed a real `RecursionError` DoS crash in all 4 Python strict JSON parsers on `n_structure_100000_opening_arrays.json`).
4. Live loopback Streamable HTTP vs `@modelcontextprotocol/sdk@1.32.3` (3x200 reqs, Apple M3 Max):
   - `blood_session`: 0.0182 ms p50 (47,864.5 req/s, 2.14 MB RSS)
   - `blood_http_bridge` (crash-isolated Python bridge + Blood): 0.1595 ms p50 (6,057.7 req/s, 25.78 MB RSS) — 1.61x faster p50, 1.74x higher req/s, and 3.36x less RAM than `@modelcontextprotocol/sdk@1.32.3` (0.2561 ms, 3,473.1 req/s, 86.53 MB RSS).
5. `nativejson-benchmark` `twitter.json` (631,514 B): 304.1 MB/s single-pass strict validation (1.81x faster than strict Python 168.4 MB/s).

Top 5 commercial applications documented in README: enterprise MCP security gateway/firewall, crash-isolated localhost IDE tool host, multi-revision MCP CI/CD conformance gate, regulated HITL approval tasks (`io.modelcontextprotocol/tasks`), and resilient SSE `Last-Event-ID` streaming broker.

Limitations: pre-alpha compiler (`0.0.21`), loopback-only HTTP bridge without built-in TLS, 17-keyword Draft 2020-12 subset, optional conformance diagnostic fixtures omitted, Wasm32 skipped locally (`wasm-ld` absent).

Repo: https://github.com/lestercrafton/blood-mcp-http
```

---

## 10. Lobsters Draft (Ready to Paste)

**Title**: `blood-mcp-http v0.2`: Zero-capability MCP Streamable HTTP vs `@modelcontextprotocol/sdk`

```text
Updated `blood-mcp-http` to `v0.2.0` (MIT OR Apache-2.0, pre-alpha on `blood 0.0.21`) after running 4 accepted public suites: `@modelcontextprotocol/conformance@0.2.0`, `json-schema-org/JSON-Schema-Test-Suite`, `nst/JSONTestSuite`, and a live loopback comparison against `@modelcontextprotocol/sdk@1.32.3` plus `nativejson-benchmark` `twitter.json`.

Highlights:
- `core/` (`caps: []`) with linear `ResponsePermit` and `SessionLease` (6 negative compiler fixtures); `cli/` (`caps: [.Stdio, .Env]`) fronted by a loopback `python3 -I` bridge with `SIGKILL` crash isolation/respawn.
- Real bugs caught: Python `RecursionError` DoS on deeply nested opening arrays across all 4 Python strict parsers, and `"const": null` treated as absent by `opt_field` in `schema.blood`.
- Verified results (Apple M3 Max): 389/389 Draft 2020-12 schema subset, 340/340 `nst/JSONTestSuite` parity (0 crashes), 13/13 official `2025-11-25` MCP conformance (43/50 `2026-07-28`), and `blood_http_bridge` 0.1595 ms p50 / 25.78 MB RSS vs `@modelcontextprotocol/sdk@1.32.3` 0.2561 ms / 86.53 MB RSS (pure `blood_session`: 0.0182 ms p50 / 2.14 MB RSS).
- 500-req synthetic suite: `blood_session` 0.0196 ms p50 (47,708.4 req/s, 2.82x Py / 2.82x Node), `blood_http_bridge` 0.1166 ms p50 (8,289.0 req/s), 4500/4500 determinism, 500/500 parity.

Limitations: pre-alpha compiler (`0.0.21`), loopback-only without built-in TLS, 17-keyword Draft 2020-12 subset, optional diagnostic conformance fixtures omitted, Wasm32 skipped locally (`wasm-ld` absent).

Repo: https://github.com/lestercrafton/blood-mcp-http
```
