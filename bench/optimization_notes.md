# Optimization & Benchmark Notes (`blood-mcp-http`)

## Environment & Protocol
- **Hardware**: Apple M3 Max (16 CPUs, 48.0 GiB RAM)
- **OS**: macOS 15.8.2 (`24H232`)
- **Runtimes**:
  - `blood 0.0.21 (#6a1e4800, store vintage #84dcf744)` (`--release --opt 3`)
  - `Python 3.13.1` (`python3 -I`)
  - `Node.js v25.4.0`
- **Workload**: 500 deterministic synthetic MCP Streamable HTTP requests (`bench/fixtures/requests_500.jsonl`, `sha256=787b581d3fbefd7c5c7d159b04e0c621273ca1a145eafbd18d0b10a7b6772052`):
  - **250 clean requests**: `initialize` (`2025-03-26`, `2025-06-18`, `2025-11-25`, `2026-07-28`), `tools/list`, `tools/call` (`echo_validated`), `notifications/initialized` (`202`), `subscriptions/listen` (`text/event-stream`), `tasks/get`, `tasks/update`, `tasks/cancel`, `GET /mcp` with `Last-Event-ID` SSE replay, `DELETE /mcp` (`204`), and `2025-03-26` JSON-RPC batch arrays.
  - **250 adversarial probes**: `bad_origin_403` (25), `bad_host_403` (20), `missing_protocol_version_400` (20), `batch_rejected` (20), `bad_accept_406` (20), `bad_content_type_415` (20), `dup_key_unicode_400` (25), `nan_literal_400` (20), `schema_violation_32602` (25), `illegal_task_transition_32602` (20), `terminated_session_reuse_404` (20), `put_method_405` (15).
- **Protocol**: 3 fresh interleaved trials rotating runtime order (`blood -> python -> node`, `python -> node -> blood`, `node -> blood -> python`) with 5 warmup items per runner before measurement.

---

## Step 1: Baseline Hotspot Inspection (Before Optimization)

Inspection of `core/src/*.blood` and `cli/src/cli.blood` identified four main hot-path bottlenecks:

1. **Byte-by-Byte Session Framing & Double JSON Passes (`cli/src/cli.blood`)**:
   - `run_session_loop` iterated every input chunk byte-by-byte (`for i in 0u64..chunk_len`) and copied every byte via `line_buf.push_byte(b)` even when the full line resided inside `chunk_buf`.
   - `parse_session_command` ran `parse_single_doc_root` (`probe.next_doc()?`) followed by a second full `Cursor` traversal to decode `SessionCommand`.
   - `process_session_line` allocated a temporary `std.json.Writer` + `str` via `std.json.encode(SessionHttpResponse { ... })` before copying into `out_buf`.
2. **Temporary String & `Vec` Allocations in HTTP Security (`core/src/http_security.blood`)**:
   - `get_single_header_ci` delegated to `get_headers_ci`, allocating a `Vec<str>` and cloning header strings on every lookup (`Host`, `Origin`, `Content-Length`, `Content-Type`, `Mcp-Session-Id`, `MCP-Protocol-Version`, `Last-Event-ID`).
   - `validate_host_header`, `validate_origin_header`, `validate_content_type_post`, `validate_accept_header`, `parse_port_strict`, `has_forbidden_authority_chars`, and `parse_q_value` called `std.bytes.of_str`, `std.text.ascii_lower_str`, `std.text.trim`, and `std.text.split` repeatedly.
   - `validate_http_security` copied `req.body` via `std.bytes.of_str(req.body)` just to read `.len()`.
3. **Redundant JSON & Schema Passes (`core/src/json_guard.blood`, `core/src/schema.blood`, `core/src/tasks.blood`)**:
   - `parse_jsonrpc_payload` executed 3 full passes (`check_single_doc` + `validate_cursor_recursive` + `validate_jsonrpc_item`), allocating/sorting `Vec<str>` on every object and calling `f.key_str()` per top-level field.
   - `validate_schema_str` re-validated both `tool.input_schema_json` and `tc.arguments_raw` from scratch on every `tools/call` and `tasks/update` even though both were already validated, and `validate_schema_cursor` scanned schema objects 7 times.
4. **Per-Request `SessionRecord` Map Removal & Response Buffer Allocations (`core/src/engine.blood`, `core/src/sse.blood`, `core/src/linear.blood`)**:
   - Every non-`initialize` `POST /mcp` removed the entire `SessionRecord` from `std.Map` and re-inserted it afterwards.
   - Response builders (`make_jsonrpc_result_body`, `make_jsonrpc_error_body`, `make_http_error_body`) and `format_sse_stream` allocated fresh `Writer` / `Bytes` buffers on every call.

---

## Step 2: Implemented Optimizations

### Optimization 1: SIMD Session Framing, Zero-Alloc HTTP Header Scanning & Single-Pass JSON-RPC Guard
- **`cli/src/cli.blood`**: Replaced the byte-by-byte `run_session_loop` scan with SIMD `std.bytes.find_byte(cv, scan_pos, chunk_len, 10u8)`, processing complete lines in-place directly from `chunk_buf.view_of()` when `line_buf.is_empty()` and bulk-appending via `push_bytes` on split chunks.
- **`core/src/http_security.blood`**: Added zero-alloc `get_single_header_idx_ci`, range-based ASCII trimming/case-insensitive matching (`trim_ascii_range`, `str_range_eq_ci`, `parse_port_strict_range`, `parse_authority_host_port_range`, `parse_q_value_range`), zero-alloc `Content-Type` / `Accept` / `Host` / `Origin` checks (removing `std.text.split`, `ascii_lower_str`, and `std.bytes.of_str` allocations), and replaced `std.bytes.of_str(req.body).len()` with `req.body.len()`.
- **`core/src/json_guard.blood`**: Fused `validate_json_with_limit` out of `parse_jsonrpc_payload` using single-pass `probe.next_doc()` + `f.key_eq` bitmask checks on top-level JSON-RPC keys (preserving `-32700` duplicate-key detection including `\uXXXX` escapes), and skipped `Vec<str>` allocation/sorting for 0-1 key objects in `validate_cursor_recursive`.

### Optimization 2: Reusable Scratch Buffer, Zero-Copy SSE/JSON Output & In-Place Session Fast Path
- **`core/src/sse.blood` & `core/src/linear.blood`**: Replaced `std.bytes.of_str` in `has_crlf` / `parse_strict_u64` with `s.byte(i)`, switched `format_sse_event_into` newline splitting to SIMD `std.bytes.find_byte(..., 10u8)`, and added `format_sse_stream_into` + `finish_sse_response_with_scratch` reusing `McpHttpEngine.scratch`.
- **`core/src/schema.blood` & `core/src/tasks.blood`**: Added `validate_schema_prevalidated_str` for already-validated tool schemas/arguments, eliminated redundant schema passes in `validate_schema_cursor`, used `s.byte(i)` in `count_utf8_scalars`, and switched `tasks.blood` / `schema.blood` / `engine.blood` field lookups to `f.key_eq(...)`.
- **`core/src/engine.blood`**: Added reusable `priv scratch: std.bytes.Bytes` to `McpHttpEngine`, added `make_jsonrpc_result_body_into` / `make_jsonrpc_error_body_into` / `make_http_error_body_into` + direct scratch serialization for synchronous tool results and `2025-03-26` batches, and introduced an in-place `std.Map.with_value_mut` fast path for rate-limiting and non-mutating single-request RPCs (`ping`, `tools/list`, `echo_validated`, notifications, etc.) avoiding `Map.remove` + `Map.insert`.
- **`cli/src/cli.blood`**: Added zero-alloc `write_session_http_response` writing directly into reusable `out_buf` and made `parse_session_command` single-pass using `Cursor.new(raw)` + `!obj.at_end()`.

---

## Step 3: Before -> Intermediate -> After Optimization Measurements (`--release --opt 3`)

Measured with `python3 -I bench/run_bench.py` (3 trials x 500 items, 5 warmup items; values are medians across 3 trials):

| Runner | Metric | Before | After Opt 1 | After Opt 2 (Final) | Total Delta (Before -> Final) |
|---|---|---:|---:|---:|---:|
| `blood_session` | Median p50 latency | `0.0230 ms` | `0.0209 ms` | `0.0209 ms` | **-9.1%** |
| `blood_session` | p95 latency | `0.0393 ms` | `0.0357 ms` | `0.0332 ms` | **-15.5%** |
| `blood_session` | p99 latency | `0.0517 ms` | `0.0529 ms` | `0.0471 ms` | **-8.9%** |
| `blood_session` | Total wall time (500 reqs) | `12.43 ms` | `11.35 ms` | `11.12 ms` | **-10.5%** |
| `blood_session` | Throughput | `40,237.1 req/s` | `44,038.5 req/s` | `44,960.7 req/s` | **+11.7% throughput** |
| `blood_http_bridge` | Median p50 latency | `0.1343 ms` | `0.1268 ms` | `0.1207 ms` | **-10.1%** |
| `blood_http_bridge` | p95 latency | `0.2024 ms` | `0.1874 ms` | `0.1916 ms` | **-5.3%** |
| `blood_http_bridge` | p99 latency | `0.2345 ms` | `0.2191 ms` | `0.2222 ms` | **-5.2%** |
| `blood_http_bridge` | Total wall time (500 reqs) | `70.61 ms` | `67.07 ms` | `64.47 ms` | **-8.7%** |
| `blood_http_bridge` | Throughput | `7,080.8 req/s` | `7,454.9 req/s` | `7,756.0 req/s` | **+9.5% throughput** |
| `blood_oneshot` | Median p50 latency | `2.6920 ms` | `2.0963 ms` | `2.1305 ms` | **-20.9%** (`fork`/`execve` bound) |

---

## Step 4: 3-Trial Interleaved Head-to-Head Summary (`python3 -I bench/recount.py`)

Reproduced offline from `bench/results/trial_{1,2,3}.csv` and `bench/results/environment.json`:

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

### Blood Speedups (Median Throughput & p50 Ratio)
- **`session`**: **2.80x** req/s vs Python (**2.88x** p50), **2.48x** req/s vs Node (**2.43x** p50)
- **`oneshot`**: **26.04x** req/s vs Python (**24.95x** p50), **38.08x** req/s vs Node (**38.89x** p50)
- **`http`**: **0.93x** req/s vs Python (**0.94x** p50), **0.74x** req/s vs Node (**0.68x** p50) (reflecting the extra Python `http_bridge.py` -> Blood pipe IPC hop that isolates `caps: []` Blood from `.Net`/`.Fs` and mitigates worker crashes)

### Correctness, Determinism & Parity
- **Within-runner determinism (all 3 trials)**: `4500/4500` (`100.00%`)
- **Cross-runtime parity (`Blood == Python == Node` session/oneshot + `blood_http_bridge`/`python_http`)**: `500/500` (`100.00%`)
- **Cross-runtime accept/reject parity (all 9 runners)**: `500/500` (`100.00%`); exact status+hash across all 9 is `491/500` (`98.20%`) because Node.js v25 `llhttp` rejects HTTP/1.1 requests missing `Host` with `400 Bad Request` before `baseline.mjs` runs, whereas Blood and Python return `403 Forbidden`.
- **Adversarial catch rate (all 9 runners)**: `750/750` (`100.00%`) rejected (`750/750` exact expected status on 8/9 runners; `723/750` exact status + `27/750` `400` parser rejection on `node_http`).
- **Clean false-rejection rate (all 9 runners)**: `0/750` (`0.00%`).
