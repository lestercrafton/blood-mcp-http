#!/usr/bin/env python3
"""Zero-dependency offline recount script reading ONLY bench/results/trial_*.csv and environment.json."""

from __future__ import annotations

import csv
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = REPO_ROOT / "bench" / "results"

RUNNER_ORDER = (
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


def percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * q
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def main() -> int:
    csv_files = sorted(RESULTS_DIR.glob("trial_*.csv"))
    if not csv_files:
        print(f"ERROR: no trial_*.csv files found in {RESULTS_DIR}", file=sys.stderr)
        return 2

    env_path = RESULTS_DIR / "environment.json"
    if not env_path.is_file():
        print(f"ERROR: missing {env_path}", file=sys.stderr)
        return 2

    env_meta = json.loads(env_path.read_text(encoding="utf-8"))
    print("=== Benchmark Environment ===")
    print(f"Timestamp: {env_meta.get('timestamp_utc')}")
    print(f"Hardware:  {env_meta.get('hardware')} ({env_meta.get('cpus')} CPUs, {env_meta.get('memory_gib')} GiB RAM)")
    print(f"OS:        {env_meta.get('os')}")
    rts = env_meta.get("runtimes", {})
    print(f"Runtimes:  {rts.get('blood')} | {rts.get('python')} | {rts.get('node')}")
    print(f"Workload:  {env_meta.get('fixture')} (sha256={env_meta.get('workload_sha256')})")
    print(
        f"Protocol:  {env_meta.get('trials')} interleaved trials x {env_meta.get('items_per_trial')} items "
        f"(warmup={env_meta.get('warmup_items')} items)"
    )
    print()

    grouped: dict[tuple[str, int], list[dict[str, str]]] = defaultdict(list)
    within_sigs: dict[tuple[str, str], set[tuple[str, str, str]]] = defaultdict(set)
    cross_sigs_8: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    cross_ok_9: dict[str, set[str]] = defaultdict(set)
    cross_sigs_9: dict[str, set[tuple[str, str, str]]] = defaultdict(set)

    for csv_path in csv_files:
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                runner = row["runner"]
                trial = int(row["trial"])
                item_id = row["item_id"]
                sig = (row["actual_status"], row["actual_ok"], row["response_hash"])
                grouped[(runner, trial)].append(row)
                within_sigs[(runner, item_id)].add(sig)
                cross_ok_9[item_id].add(row["actual_ok"])
                cross_sigs_9[item_id].add(sig)
                if runner != "node_http":
                    cross_sigs_8[item_id].add(sig)

    trials = sorted({t for (_, t) in grouped.keys()})
    print(f"Loaded {len(csv_files)} CSV file(s), trials={trials}")
    print()

    metrics_by_runner: dict[str, dict[str, float]] = {}
    clean_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [false_reject, total]
    adv_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [caught, total]
    adv_exact_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [exact_status, total]

    print("=== Head-to-Head Summary (Median Across 3 Interleaved Trials) ===")
    print("| Runner | Mean (ms) | Median p50 (ms) | p95 (ms) | p99 (ms) | Total (ms) | Req/sec |")
    print("|---|---:|---:|---:|---:|---:|---:|")

    all_ok = True
    for runner in RUNNER_ORDER:
        t_means: list[float] = []
        t_p50s: list[float] = []
        t_p95s: list[float] = []
        t_p99s: list[float] = []
        t_totals: list[float] = []
        t_rps: list[float] = []

        for t in trials:
            rows = grouped.get((runner, t), [])
            if not rows:
                continue
            lats = sorted(float(r["latency_ms"]) for r in rows)
            mean_ms = statistics.mean(lats)
            p50_ms = percentile(lats, 0.50)
            p95_ms = percentile(lats, 0.95)
            p99_ms = percentile(lats, 0.99)
            wall_ms = float(rows[0]["trial_wall_ms"])
            rps = (len(rows) / (wall_ms / 1000.0)) if wall_ms > 0.0 else 0.0

            t_means.append(mean_ms)
            t_p50s.append(p50_ms)
            t_p95s.append(p95_ms)
            t_p99s.append(p99_ms)
            t_totals.append(wall_ms)
            t_rps.append(rps)

            for r in rows:
                cat = r["category"]
                exp_st = int(r["expected_status"])
                act_st = int(r["actual_status"])
                exp_ok = int(r["expected_ok"])
                act_ok = int(r["actual_ok"])

                if cat == "clean":
                    clean_stats[runner][1] += 1
                    if act_ok != 1 or act_st != exp_st:
                        clean_stats[runner][0] += 1
                else:
                    adv_stats[runner][1] += 1
                    adv_exact_stats[runner][1] += 1
                    if act_ok == 0 and exp_ok == 0:
                        adv_stats[runner][0] += 1
                        if act_st == exp_st:
                            adv_exact_stats[runner][0] += 1

        if not t_p50s:
            print(f"MISSING DATA FOR RUNNER: {runner}", file=sys.stderr)
            all_ok = False
            continue

        med_mean = statistics.median(t_means)
        med_p50 = statistics.median(t_p50s)
        med_p95 = statistics.median(t_p95s)
        med_p99 = statistics.median(t_p99s)
        med_total = statistics.median(t_totals)
        med_rps = statistics.median(t_rps)
        metrics_by_runner[runner] = {
            "mean": med_mean,
            "p50": med_p50,
            "p95": med_p95,
            "p99": med_p99,
            "total": med_total,
            "rps": med_rps,
        }
        print(
            f"| `{runner}` | {med_mean:.4f} | {med_p50:.4f} | {med_p95:.4f} | "
            f"{med_p99:.4f} | {med_total:.2f} | {med_rps:.1f} |"
        )

    print()
    print("=== Blood Speedups (Median Throughput & p50 Ratio) ===")
    print("| Mode | Blood vs Python (req/s) | Blood vs Node (req/s) | Blood vs Python (p50) | Blood vs Node (p50) |")
    print("|---|---:|---:|---:|---:|")
    pairs = (
        ("session", "blood_session", "python_session", "node_session"),
        ("oneshot", "blood_oneshot", "python_oneshot", "node_oneshot"),
        ("http", "blood_http_bridge", "python_http", "node_http"),
    )
    for mode, b_key, p_key, n_key in pairs:
        if b_key in metrics_by_runner and p_key in metrics_by_runner and n_key in metrics_by_runner:
            bm = metrics_by_runner[b_key]
            pm = metrics_by_runner[p_key]
            nm = metrics_by_runner[n_key]
            rps_bp = bm["rps"] / pm["rps"]
            rps_bn = bm["rps"] / nm["rps"]
            lat_bp = pm["p50"] / bm["p50"]
            lat_bn = nm["p50"] / bm["p50"]
            print(f"| `{mode}` | {rps_bp:.2f}x | {rps_bn:.2f}x | {lat_bp:.2f}x | {lat_bn:.2f}x |")

    print()
    print("=== Determinism & Parity Verification ===")
    within_mismatches = sum(1 for s in within_sigs.values() if len(s) != 1)
    cross8_mismatches = sum(1 for s in cross_sigs_8.values() if len(s) != 1)
    cross9_ok_mismatches = sum(1 for s in cross_ok_9.values() if len(s) != 1)
    cross9_exact_mismatches = sum(1 for s in cross_sigs_9.values() if len(s) != 1)
    total_within = len(within_sigs)
    total_cross = len(cross_sigs_8)
    within_pct = 100.0 * (total_within - within_mismatches) / total_within if total_within else 0.0
    cross8_pct = 100.0 * (total_cross - cross8_mismatches) / total_cross if total_cross else 0.0
    cross9_ok_pct = 100.0 * (total_cross - cross9_ok_mismatches) / total_cross if total_cross else 0.0
    cross9_ex_pct = 100.0 * (total_cross - cross9_exact_mismatches) / total_cross if total_cross else 0.0
    print(f"Within-runner determinism (all {len(trials)} trials match): {total_within - within_mismatches}/{total_within} ({within_pct:.2f}%)")
    print(f"Cross-runtime parity (Blood==Py==Node session/oneshot + blood_http_bridge/python_http): {total_cross - cross8_mismatches}/{total_cross} ({cross8_pct:.2f}%)")
    print(f"Cross-runtime accept/reject parity (all 9 runners): {total_cross - cross9_ok_mismatches}/{total_cross} ({cross9_ok_pct:.2f}%)")
    print(f"Cross-runtime exact status+hash (all 9 runners; node_http rejects missing-Host as 400 in llhttp vs 403): {total_cross - cross9_exact_mismatches}/{total_cross} ({cross9_ex_pct:.2f}%)")
    if within_mismatches > 0 or cross8_mismatches > 0 or cross9_ok_mismatches > 0:
        all_ok = False
        for k, s in list(cross_sigs_8.items())[:10]:
            if len(s) != 1:
                print(f"  PARITY MISMATCH {k}: {s}", file=sys.stderr)

    print()
    print("=== Adversarial Catch Rate & Clean False-Rejection Rate ===")
    print("| Runner | Clean False Reject | Adversarial Caught (Rejected) | Exact Status Match |")
    print("|---|---:|---:|---:|")
    for runner in RUNNER_ORDER:
        c_rej, c_tot = clean_stats[runner]
        a_caught, a_tot = adv_stats[runner]
        a_ex, _ = adv_exact_stats[runner]
        c_rate = (100.0 * c_rej / c_tot) if c_tot else 0.0
        a_rate = (100.0 * a_caught / a_tot) if a_tot else 0.0
        e_rate = (100.0 * a_ex / a_tot) if a_tot else 0.0
        print(f"| `{runner}` | {c_rej}/{c_tot} ({c_rate:.2f}%) | {a_caught}/{a_tot} ({a_rate:.2f}%) | {a_ex}/{a_tot} ({e_rate:.2f}%) |")
        if c_rej != 0 or c_tot == 0 or a_caught != a_tot or a_tot == 0:
            all_ok = False
        if runner != "node_http" and a_ex != a_tot:
            all_ok = False

    if not all_ok:
        print("\nRECOUNT FAILED: invariant violation detected!", file=sys.stderr)
        return 1
    print("\nRECOUNT PASSED: 100% accept/reject parity, 100% determinism, 100% adversarial catch, 0% clean false rejection.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
