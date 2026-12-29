# Security Policy

## Supported Versions

Security fixes apply to the current `blood-mcp-http` `0.3.x` release line and the `blood-mcp-http/v1` envelope schema.

## Trust Boundaries & Architecture

`blood-mcp-http` isolates pure MCP Streamable HTTP protocol evaluation from host network binding and editor integration via Blood's capability system and bounded Python 3.10+ stdlib wrappers:

- **`core/` (`caps: []`)**: Zero capabilities. Cannot access the filesystem, network, stdio, environment, clock, randomness, subprocesses, or FFI. Uses Blood linear types (`ResponsePermit`, `SessionLease`) so inbound HTTP requests cannot be dropped or double-answered and session leases must be explicitly committed or terminated.
- **`cli/` (`caps: [.Stdio, .Env]`)**: Reads bounded NDJSON/JSON envelopes from stdin (capped at 1 MiB) and writes structured JSON receipts to stdout. It holds no `.Fs`, `.Net`, `.Process`, `.Clock`, `.Random`, or `.Ffi` capabilities.
- **`host/http_bridge.py` (`python3 -I`)**:
  - Binds loopback addresses (`127.0.0.1` or `::1`) only; non-loopback `--host` values are rejected at startup.
  - Enforces a 1 MiB (`1,048,576`-byte) payload cap, validates `Content-Length` strictly, and applies a 10-second worker read timeout (`kill()` + `wait()` on timeout).
  - Isolates `cli/blood-mcp-http --session` subprocess crashes, exits, or timeouts by cleaning up the child, incrementing the respawn counter (`/healthz`), returning a sanitized `503 Service Unavailable`, and spawning a fresh worker without crashing the HTTP server.
- **`mcp_stdio.py` (`python3 -I`)**:
  - Runs in Python isolated mode (`-I`) using standard library modules only.
  - Enforces a 1 MiB (`1,048,576`-byte) line cap on stdin JSON-RPC requests.
  - Rejects duplicate JSON object keys at all nesting levels (including `\uXXXX` escapes), invalid UTF-8, and non-RFC-8259 `NaN`, `Infinity`, and `-Infinity` literals.
  - Applies a sliding-window rate limit (60 calls / 10s) and returns `isError: true` denials cleanly.
  - Exposes bounded inline tools only (`additionalProperties: false`, zero filesystem path parameters) and strips filesystem paths, environment variables, and Python tracebacks from error responses.
- **`agensi/blood-mcp-http-check/scripts/mcp_http_verify.py` (`python3 -I`)**:
  - Offline stdlib-only verifier with bounded input and zero network or external provider calls.

## Explicit Non-Goals ("What This Does Not Prove")

- `blood-mcp-http` verifies MCP Streamable HTTP framing, Origin/Host/Accept/Content-Type/Session/Protocol-Version headers, SSE event history, task state transitions, and JSON Schema invariants in the Blood protocol engine. It does **not** implement TLS termination, OAuth 2.1 / JWT token verification, or remote authentication.
- Blood's unaudited cryptography and TLS packages (`std.crypto`, `pkg/tls`, `pkg/jwt`, `std.hash` BLAKE3, `std.SecureMap.new()`) are intentionally never used.
- `host/http_bridge.py` is a loopback-only development/conformance bridge and must not be exposed directly to untrusted public networks without an audited reverse proxy and TLS/auth layer.
- `blood-mcp-http` does not sandbox external tools or processes invoked outside its harness.

## Reporting a Vulnerability

If you discover a security issue (such as a parser panic, capability boundary bypass, linear-type soundness bypass, Host/Origin validation bypass, path/traceback leak in `host/http_bridge.py` or `mcp_stdio.py`, or resource exhaustion):

1. **Do not** open a public issue with exploit details before coordination.
2. Report the issue privately to the repository maintainer (Lester Crafton) with:
   - Affected component (`core/`, `cli/`, `host/http_bridge.py`, `mcp_stdio.py`, or `agensi/`) and tested Blood/Python version.
   - A minimal, redacted reproduction payload (no credentials, tokens, or private data).
   - Expected vs. observed behavior.
3. Initial acknowledgement target: within 72 hours, with a coordinated fix and regression fixture in `negative/`, `bench/conformance.py`, `bench/test_http_bridge.py`, or `bench/test_mcp.py`.
