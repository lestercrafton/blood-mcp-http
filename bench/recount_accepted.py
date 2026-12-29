#!/usr/bin/env python3
"""Zero-dependency offline recount script for bench/results/accepted/*.csv."""

from __future__ import annotations

import csv
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ACCEPTED_DIR = REPO_ROOT / "bench" / "results" / "accepted"


def percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * q
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def main() -> int:
    env_path = ACCEPTED_DIR / "environment.json"
    if not env_path.is_file():
        print(f"ERROR: missing {env_path}", file=sys.stderr)
        return 2
    env = json.loads(env_path.read_text(encoding="utf-8"))
    print("=== Accepted External Benchmarks Environment (blood-mcp-http v0.2.0) ===")
    print(f"Hardware: {env['hardware']} ({env['cpus']} CPUs, {env['memory_gib']} GiB RAM)")
    print(f"OS:       {env['os']}")
    rts = env["runtimes"]
    print(f"Runtimes: {rts['blood']} | {rts['python']} | {rts['node']}")
    for k, v in env["upstreams"].items():
        print(f"  - {k}: {v['repo']} @ {v['commit']} ({v['license']})")
    print()

    # Suite A
    mc = read_csv(ACCEPTED_DIR / "mcp_conformance.csv")
    print("=== Suite A: @modelcontextprotocol/conformance@0.2.0 ===")
    by_sc: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    for r in mc:
        by_sc[(r["spec_version"], r["scenario"])].append(r)
    tot_s = tot_a = 0
    for (sv, sc), rows in by_sc.items():
        s = sum(1 for r in rows if r["status"] == "SUCCESS")
        f = sum(1 for r in rows if r["status"] == "FAILURE")
        w = sum(1 for r in rows if r["status"] == "WARNING")
        sk = sum(1 for r in rows if r["status"] == "SKIPPED")
        notes = sorted({r["note"] for r in rows if r["note"]})
        tot_s += s
        tot_a += len(rows)
        note_str = f" ({', '.join(notes)})" if notes else ""
        print(f"  {sv} {sc:<28} {s:>2}/{len(rows):<2} SUCCESS (fail={f}, warn={w}, skip={sk}){note_str}")
    print(f"  TOTAL: {tot_s}/{tot_a} SUCCESS")
    print()

    # Suite B
    js = read_csv(ACCEPTED_DIR / "json_schema_suite.csv")
    print("=== Suite B: json-schema-org/JSON-Schema-Test-Suite (Draft 2020-12) ===")
    b_ok = sum(1 for r in js if r["blood_ok"] == "true")
    s_ok = sum(1 for r in js if r["skill_ok"] == "true")
    par = sum(1 for r in js if r["parity"] == "true")
    print(f"  Blood pass:        {b_ok}/{len(js)} ({100.0 * b_ok / len(js):.2f}%)")
    print(f"  Skill pass:        {s_ok}/{len(js)} ({100.0 * s_ok / len(js):.2f}%)")
    print(f"  Blood==Skill par:  {par}/{len(js)} ({100.0 * par / len(js):.2f}%)")
    full_path = ACCEPTED_DIR / "json_schema_suite_full_v040.json"
    if full_path.is_file():
        full = json.loads(full_path.read_text(encoding="utf-8"))
        print(
            f"  v0.4.0 Full Core:  {full['passed']}/{full['total']} "
            f"({full['pass_pct']:.2f}%) | FAIL={full['failed']} | UNSUP={full['unsupported']}"
        )
    b_fail = [r for r in js if r["blood_ok"] != "true"]
    if b_fail:
        print(f"  Blood failures ({len(b_fail)}):")
        for r in b_fail[:15]:
            print(f"    - {r['file']}: {r['group']} / {r['test']} (exp={r['expected']}, blood={r['blood_valid']}, skill={r['skill_valid']})")
    print()

    # Suite C
    jts = read_csv(ACCEPTED_DIR / "json_testsuite.csv")
    print("=== Suite C1: nst/JSONTestSuite (RFC 8259 Conformance) ===")
    parsers = ("blood_json_guard", "http_bridge", "mcp_stdio", "agensi_skill", "python_stdlib", "node_v8")
    print(f"{'Parser':<18} {'y_* acc':>9} {'n_* rej':>9} {'i_* a/r':>10} {'xform a/r':>11} {'crash':>6}")
    print("-" * 68)
    for p in parsers:
        ya = sum(1 for r in jts if r["category"] == "y" and r[p] == "accept")
        yt = sum(1 for r in jts if r["category"] == "y")
        nr = sum(1 for r in jts if r["category"] == "n" and r[p] == "reject")
        nt = sum(1 for r in jts if r["category"] == "n")
        ia = sum(1 for r in jts if r["category"] == "i" and r[p] == "accept")
        ir = sum(1 for r in jts if r["category"] == "i" and r[p] == "reject")
        ta = sum(1 for r in jts if r["category"] == "transform" and r[p] == "accept")
        tr = sum(1 for r in jts if r["category"] == "transform" and r[p] == "reject")
        cr = sum(1 for r in jts if r[p] == "crash")
        print(f"{p:<18} {f'{ya}/{yt}':>9} {f'{nr}/{nt}':>9} {f'{ia}/{ir}':>10} {f'{ta}/{tr}':>11} {cr:>6}")
    par4 = sum(1 for r in jts if r["blood_json_guard"] == r["http_bridge"] == r["mcp_stdio"] == r["agensi_skill"])
    print(f"  Blood==Bridge==MCP==Skill parity: {par4}/{len(jts)} ({100.0 * par4 / len(jts):.2f}%)")
    print()

    diff = read_csv(ACCEPTED_DIR / "json_interop_differential.csv")
    print("=== Suite C2: JSON Security Interoperability Differential ===")
    for r in diff:
        print(
            f"  {r['case_id']:<24} guard={r['blood_json_guard']:<6} bridge={r['http_bridge']:<6} "
            f"mcp={r['mcp_stdio']:<6} skill={r['agensi_skill']:<6} py={r['python_stdlib']:<6} node={r['node_v8']:<6}"
        )
    print()

    # Suite D1
    print("=== Corrected D1 (Blood 0.0.25): 4 sessions × 50 measured requests per trial ===")
    runners = ("blood_session", "blood_http_bridge", "node_mcp_sdk_http", "python_http", "node_http")
    by_runner: dict[str, list[list[float]]] = defaultdict(list)
    rss_by_runner: dict[str, list[float]] = defaultdict(list)
    for t in (1, 2, 3):
        rows = read_csv(ACCEPTED_DIR / f"sdk_http_validated_trial_{t}.csv")
        grp: dict[str, list[dict[str, str]]] = defaultdict(list)
        for r in rows:
            grp[r["runner"]].append(r)
        if set(grp) != set(runners):
            raise ValueError(f"Unexpected runner set in trial {t}")
        for rn, rs in grp.items():
            if len(rs) != 200 or any(
                row["ok"] != "true" or int(row["trial"]) != t or int(row["seq"]) != i
                or int(row["session"]) != i // 50 + 1
                or row["op"] != ("tools/call" if i % 2 else "tools/list")
                for i, row in enumerate(rs)
            ):
                raise ValueError(f"Invalid or incomplete responses for {rn}, trial {t}")
            by_runner[rn].append(sorted(float(x["latency_ms"]) for x in rs))
            rss_by_runner[rn].append(statistics.median(float(x["rss_mb"]) for x in rs))
    print(f"{'Runner':<20} {'p50 (ms)':>10} {'p95 (ms)':>10} {'p99 (ms)':>10} {'valid':>10} {'RSS (MB)':>10}")
    print("-" * 74)
    for rn in runners:
        p50 = statistics.median(percentile(v, 0.50) for v in by_runner[rn])
        p95 = statistics.median(percentile(v, 0.95) for v in by_runner[rn])
        p99 = statistics.median(percentile(v, 0.99) for v in by_runner[rn])
        valid = sum(map(len, by_runner[rn]))
        rss = statistics.median(rss_by_runner[rn])
        print(f"{rn:<20} {p50:>10.4f} {p95:>10.4f} {p99:>10.4f} {valid:>6}/600 {rss:>10.2f}")
    print()

    # Suite D2
    print("=== Suite D2: nativejson-benchmark twitter.json (631,514 B) ===")
    tw_by_runner: dict[str, list[float]] = defaultdict(list)
    byte_len = 631514
    for t in (1, 2, 3):
        rows = read_csv(ACCEPTED_DIR / f"twitter_json_trial_{t}.csv")
        grp = defaultdict(list)
        for r in rows:
            grp[r["runner"]].append(float(r["latency_ms"]))
            byte_len = int(r["bytes"])
        for rn, vals in grp.items():
            tw_by_runner[rn].append(statistics.median(vals))
    for rn in ("blood_validate", "python_strict_validate", "node_parse_nonstrict"):
        if rn not in tw_by_runner:
            continue
        med = statistics.median(tw_by_runner[rn])
        mbs = (byte_len / (1024.0 * 1024.0)) / (med / 1000.0)
        print(f"  {rn:<24} med={med:.4f} ms  ({mbs:.1f} MB/s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
