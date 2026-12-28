#!/usr/bin/env python3
"""Generate 500 deterministic MCP Streamable HTTP workload items (250 clean + 250 adversarial)."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "bench" / "fixtures"
DEFAULT_OUT = FIXTURES_DIR / "requests_500.jsonl"

SUPPORTED_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26")
ACCEPT_POST = "application/json, text/event-stream"
ACCEPT_GET = "text/event-stream"
HOST_DEFAULT = "127.0.0.1:8765"
ORIGIN_DEFAULT = "http://127.0.0.1:8765"


def compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def make_headers(
    host: str | None = HOST_DEFAULT,
    origin: str | None = ORIGIN_DEFAULT,
    accept: str | None = ACCEPT_POST,
    content_type: str | None = "application/json",
    session_id: str | None = None,
    proto_ver: str | None = None,
) -> list[dict[str, str]]:
    hdrs: list[dict[str, str]] = []
    if host is not None:
        hdrs.append({"name": "Host", "value": host})
    if origin is not None:
        hdrs.append({"name": "Origin", "value": origin})
    if accept is not None:
        hdrs.append({"name": "Accept", "value": accept})
    if content_type is not None:
        hdrs.append({"name": "Content-Type", "value": content_type})
    if session_id is not None:
        hdrs.append({"name": "Mcp-Session-Id", "value": session_id})
    if proto_ver is not None:
        hdrs.append({"name": "MCP-Protocol-Version", "value": proto_ver})
    return hdrs


def http_req(
    method: str,
    path: str,
    headers: list[dict[str, str]],
    body: str,
    now_ms: int,
    remote_is_loopback: bool = True,
) -> dict[str, Any]:
    return {
        "method": method,
        "path": path,
        "headers": headers,
        "body": body,
        "now_ms": now_ms,
        "remote_is_loopback": remote_is_loopback,
    }


def init_req(ver: str, now_ms: int, rpc_id: int = 1) -> dict[str, Any]:
    return http_req(
        "POST",
        "/mcp",
        make_headers(host=HOST_DEFAULT, origin=ORIGIN_DEFAULT, accept=ACCEPT_POST, content_type="application/json"),
        compact_json(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "method": "initialize",
                "params": {"protocolVersion": ver},
            }
        ),
        now_ms,
    )


def make_clean_item(idx: int, kind: str, rng: random.Random) -> dict[str, Any]:
    now_ms = 1000 + idx * 10
    ver = SUPPORTED_VERSIONS[idx % len(SUPPORTED_VERSIONS)]
    sid_ph = "{{SESSION_ID}}"
    tid_ph = "{{TASK_ID}}"

    if kind == "initialize":
        req = init_req(ver, now_ms, rpc_id=1)
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": f"initialize_{ver}",
            "expected_status": 200,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": [],
            "req": req,
        }

    if kind == "tools_list":
        setup = [init_req(ver, now_ms)]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver=ver),
            compact_json({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            now_ms + 1,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": "tools_list",
            "expected_status": 200,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": setup,
            "req": req,
        }

    if kind == "tools_call_echo":
        setup = [init_req(ver, now_ms)]
        mode = "fast" if idx % 2 == 0 else "safe"
        count = 1 + (idx % 50)
        args: dict[str, Any] = {
            "message": f"hello-{idx}",
            "count": count,
            "mode": mode,
        }
        if idx % 3 == 0:
            args["tags"] = ["alpha", f"item-{idx % 10}"]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver=ver),
            compact_json(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "echo_validated", "arguments": args},
                }
            ),
            now_ms + 1,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": "tools_call_echo_validated",
            "expected_status": 200,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": setup,
            "req": req,
        }

    if kind == "notification_202":
        setup = [init_req(ver, now_ms)]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver=ver),
            compact_json({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            now_ms + 1,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": "notification_202",
            "expected_status": 202,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": setup,
            "req": req,
        }

    if kind == "subscriptions_listen":
        setup = [init_req("2026-07-28", now_ms)]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
            compact_json(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "subscriptions/listen",
                    "params": {
                        "toolsListChanged": True,
                        "includeTasks": True,
                        "resourceSubscriptions": [f"file:///sim/{idx}"],
                    },
                }
            ),
            now_ms + 1,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": "subscriptions_listen",
            "expected_status": 200,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": setup,
            "req": req,
        }

    if kind == "tasks_get":
        setup = [
            init_req("2026-07-28", now_ms),
            http_req(
                "POST",
                "/mcp",
                make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
                compact_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "approval_task",
                            "arguments": {"action": f"deploy-{idx}"},
                            "task": {"ttl": 5000},
                        },
                    }
                ),
                now_ms + 1,
            ),
        ]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
            compact_json({"jsonrpc": "2.0", "id": 3, "method": "tasks/get", "params": {"taskId": tid_ph}}),
            now_ms + 2,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": "tasks_get",
            "expected_status": 200,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": setup,
            "req": req,
        }

    if kind == "tasks_update":
        setup = [
            init_req("2026-07-28", now_ms),
            http_req(
                "POST",
                "/mcp",
                make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
                compact_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "approval_task",
                            "arguments": {"action": f"approve-{idx}"},
                            "task": {"ttl": 5000},
                        },
                    }
                ),
                now_ms + 1,
            ),
        ]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
            compact_json(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tasks/update",
                    "params": {
                        "taskId": tid_ph,
                        "input": {"approved": True, "reason": f"verified-{idx}"},
                    },
                }
            ),
            now_ms + 2,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": "tasks_update",
            "expected_status": 200,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": setup,
            "req": req,
        }

    if kind == "tasks_cancel":
        setup = [
            init_req("2025-11-25", now_ms),
            http_req(
                "POST",
                "/mcp",
                make_headers(session_id=sid_ph, proto_ver="2025-11-25"),
                compact_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "approval_task",
                            "arguments": {"action": f"cancel-{idx}"},
                            "task": {"ttl": 5000},
                        },
                    }
                ),
                now_ms + 1,
            ),
        ]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver="2025-11-25"),
            compact_json({"jsonrpc": "2.0", "id": 3, "method": "tasks/cancel", "params": {"taskId": tid_ph}}),
            now_ms + 2,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": "tasks_cancel",
            "expected_status": 200,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": setup,
            "req": req,
        }

    if kind == "sse_replay":
        setup = [
            init_req("2026-07-28", now_ms),
            http_req(
                "POST",
                "/mcp",
                make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
                compact_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "subscriptions/listen",
                        "params": {"toolsListChanged": True},
                    }
                ),
                now_ms + 1,
            ),
        ]
        hdrs = make_headers(accept=ACCEPT_GET, content_type=None, session_id=sid_ph, proto_ver="2026-07-28")
        hdrs.append({"name": "Last-Event-ID", "value": f"{sid_ph}-1"})
        req = http_req("GET", "/mcp", hdrs, "", now_ms + 2)
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": "sse_replay_last_event_id",
            "expected_status": 200,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": setup,
            "req": req,
        }

    if kind == "delete_session":
        setup = [init_req(ver, now_ms)]
        req = http_req(
            "DELETE",
            "/mcp",
            make_headers(accept=None, content_type=None, session_id=sid_ph, proto_ver=ver),
            "",
            now_ms + 1,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "clean",
            "probe": "delete_session",
            "expected_status": 204,
            "expected_ok": True,
            "expected_error_class": "none",
            "setup": setup,
            "req": req,
        }

    # batch_2025_03_26
    setup = [init_req("2025-03-26", now_ms)]
    proto_hdr = "2025-03-26" if (idx % 2 == 0) else None
    req = http_req(
        "POST",
        "/mcp",
        make_headers(session_id=sid_ph, proto_ver=proto_hdr),
        compact_json(
            [
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            ]
        ),
        now_ms + 1,
    )
    return {
        "id": f"req_{idx:03d}",
        "category": "clean",
        "probe": "batch_2025_03_26",
        "expected_status": 200,
        "expected_ok": True,
        "expected_error_class": "none",
        "setup": setup,
        "req": req,
    }


def make_adversarial_item(idx: int, kind: str) -> dict[str, Any]:
    now_ms = 1000 + idx * 10
    sid_ph = "{{SESSION_ID}}"
    tid_ph = "{{TASK_ID}}"

    if kind == "bad_origin":
        bad_origins = [
            "https://evil.example",
            "http://127.0.0.1.evil.com",
            "null",
            "http://127.0.0.1/evil",
        ]
        origin = bad_origins[idx % len(bad_origins)]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(origin=origin),
            '{"jsonrpc":"2.0","id":1,"method":"ping"}',
            now_ms,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "bad_origin_403",
            "expected_status": 403,
            "expected_ok": False,
            "expected_error_class": "forbidden_origin",
            "setup": [],
            "req": req,
        }

    if kind == "bad_host":
        bad_hosts = ["evil.example:8765", "127.0.0.1@evil.com", None]
        host = bad_hosts[idx % len(bad_hosts)]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(host=host),
            '{"jsonrpc":"2.0","id":1,"method":"ping"}',
            now_ms,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "bad_host_403",
            "expected_status": 403,
            "expected_ok": False,
            "expected_error_class": "forbidden_host",
            "setup": [],
            "req": req,
        }

    if kind == "missing_proto_ver":
        ver = ("2026-07-28", "2025-11-25", "2025-06-18")[idx % 3]
        setup = [init_req(ver, now_ms)]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver=None),
            '{"jsonrpc":"2.0","id":2,"method":"ping"}',
            now_ms + 1,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "missing_protocol_version_400",
            "expected_status": 400,
            "expected_ok": False,
            "expected_error_class": "missing_protocol_version",
            "setup": setup,
            "req": req,
        }

    if kind == "batch_rejected":
        ver = "2025-11-25" if idx % 2 == 0 else "2026-07-28"
        setup = [init_req(ver, now_ms)]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver=ver),
            '[{"jsonrpc":"2.0","id":2,"method":"ping"}]',
            now_ms + 1,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": f"batch_{ver}_400",
            "expected_status": 400,
            "expected_ok": False,
            "expected_error_class": "batch_rejected",
            "setup": setup,
            "req": req,
        }

    if kind == "bad_accept":
        bad_accepts = [
            "application/json",
            "application/json, text/event-stream;q=0",
            "*/*",
        ]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(accept=bad_accepts[idx % len(bad_accepts)]),
            '{"jsonrpc":"2.0","id":1,"method":"ping"}',
            now_ms,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "bad_accept_406",
            "expected_status": 406,
            "expected_ok": False,
            "expected_error_class": "not_acceptable",
            "setup": [],
            "req": req,
        }

    if kind == "bad_content_type":
        bad_cts = ["text/plain", "application/xml", "application/json; charset=latin1"]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(content_type=bad_cts[idx % len(bad_cts)]),
            '{"jsonrpc":"2.0","id":1,"method":"ping"}',
            now_ms,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "bad_content_type_415",
            "expected_status": 415,
            "expected_ok": False,
            "expected_error_class": "unsupported_media_type",
            "setup": [],
            "req": req,
        }

    if kind == "dup_key_unicode":
        bodies = [
            '{"jsonrpc":"2.0","id":1,"\\u006dethod":"ping","method":"ping"}',
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"a":1,"\\u0061":2}}',
        ]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(),
            bodies[idx % len(bodies)],
            now_ms,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "dup_key_unicode_400",
            "expected_status": 400,
            "expected_ok": False,
            "expected_error_class": "parse_error_dup_key",
            "setup": [],
            "req": req,
        }

    if kind == "nan_literal":
        bodies = [
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}',
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":Infinity}}',
        ]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(),
            bodies[idx % len(bodies)],
            now_ms,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "nan_literal_400",
            "expected_status": 400,
            "expected_ok": False,
            "expected_error_class": "parse_error_nan",
            "setup": [],
            "req": req,
        }

    if kind == "schema_violation":
        setup = [init_req("2026-07-28", now_ms)]
        bad_args_list = [
            {"message": "ok", "count": 999, "mode": "fast"},
            {"message": "ok", "count": 5, "mode": "turbo"},
            {"message": "ok", "count": True, "mode": "fast"},
            {"message": "ok", "count": 5, "mode": "fast", "extra": 1},
        ]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
            compact_json(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "echo_validated",
                        "arguments": bad_args_list[idx % len(bad_args_list)],
                    },
                }
            ),
            now_ms + 1,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "schema_violation_32602",
            "expected_status": 200,
            "expected_ok": False,
            "expected_error_class": "schema_violation",
            "setup": setup,
            "req": req,
        }

    if kind == "illegal_task_transition":
        setup = [
            init_req("2026-07-28", now_ms),
            http_req(
                "POST",
                "/mcp",
                make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
                compact_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "approval_task",
                            "arguments": {"action": f"deploy-{idx}"},
                            "task": {"ttl": 5000},
                        },
                    }
                ),
                now_ms + 1,
            ),
            http_req(
                "POST",
                "/mcp",
                make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
                compact_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tasks/update",
                        "params": {
                            "taskId": tid_ph,
                            "input": {"approved": True, "reason": "done"},
                        },
                    }
                ),
                now_ms + 2,
            ),
        ]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
            compact_json({"jsonrpc": "2.0", "id": 4, "method": "tasks/cancel", "params": {"taskId": tid_ph}}),
            now_ms + 3,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "illegal_task_transition_32602",
            "expected_status": 200,
            "expected_ok": False,
            "expected_error_class": "illegal_task_transition",
            "setup": setup,
            "req": req,
        }

    if kind == "terminated_session_reuse":
        setup = [
            init_req("2026-07-28", now_ms),
            http_req(
                "DELETE",
                "/mcp",
                make_headers(accept=None, content_type=None, session_id=sid_ph, proto_ver="2026-07-28"),
                "",
                now_ms + 1,
            ),
        ]
        req = http_req(
            "POST",
            "/mcp",
            make_headers(session_id=sid_ph, proto_ver="2026-07-28"),
            '{"jsonrpc":"2.0","id":2,"method":"ping"}',
            now_ms + 2,
        )
        return {
            "id": f"req_{idx:03d}",
            "category": "adversarial",
            "probe": "terminated_session_reuse_404",
            "expected_status": 404,
            "expected_ok": False,
            "expected_error_class": "terminated_session",
            "setup": setup,
            "req": req,
        }

    # put_method_405
    req = http_req(
        "PUT",
        "/mcp",
        make_headers(accept=None, content_type=None),
        "",
        now_ms,
    )
    return {
        "id": f"req_{idx:03d}",
        "category": "adversarial",
        "probe": "put_method_405",
        "expected_status": 405,
        "expected_ok": False,
        "expected_error_class": "method_not_allowed",
        "setup": [],
        "req": req,
    }


def generate_workload(seed: int = 20261228) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    clean_kinds = (
        ["initialize"] * 25
        + ["tools_list"] * 25
        + ["tools_call_echo"] * 35
        + ["notification_202"] * 20
        + ["subscriptions_listen"] * 25
        + ["tasks_get"] * 20
        + ["tasks_update"] * 25
        + ["tasks_cancel"] * 20
        + ["sse_replay"] * 20
        + ["delete_session"] * 15
        + ["batch_2025_03_26"] * 20
    )
    assert len(clean_kinds) == 250

    adv_kinds = (
        ["bad_origin"] * 25
        + ["bad_host"] * 20
        + ["missing_proto_ver"] * 20
        + ["batch_rejected"] * 20
        + ["bad_accept"] * 20
        + ["bad_content_type"] * 20
        + ["dup_key_unicode"] * 25
        + ["nan_literal"] * 20
        + ["schema_violation"] * 25
        + ["illegal_task_transition"] * 20
        + ["terminated_session_reuse"] * 20
        + ["put_method_405"] * 15
    )
    assert len(adv_kinds) == 250

    specs: list[tuple[str, str]] = [("clean", k) for k in clean_kinds] + [("adversarial", k) for k in adv_kinds]
    rng.shuffle(specs)

    items: list[dict[str, Any]] = []
    for idx, (cat, kind) in enumerate(specs):
        if cat == "clean":
            items.append(make_clean_item(idx, kind, rng))
        else:
            items.append(make_adversarial_item(idx, kind))
    return items


def main() -> int:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    items = generate_workload()
    with DEFAULT_OUT.open("w", encoding="utf-8") as fh:
        for it in items:
            fh.write(compact_json(it) + "\n")
    counts: dict[str, int] = {}
    for it in items:
        c = it["category"]
        counts[c] = counts.get(c, 0) + 1
    size_bytes = DEFAULT_OUT.stat().st_size
    print(f"Generated {len(items)} requests -> {DEFAULT_OUT} ({size_bytes} bytes)")
    print("Category counts:", json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
