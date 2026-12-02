#!/usr/bin/env python3
"""Unblinds locked grades against blind_key_<run_id>.json and prints provider scorecards."""

import argparse
import json
from collections import defaultdict
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", default="run-01")
    args = parser.parse_args()

    key_map = json.loads(Path(f"results/blind_key_{args.run_id}.json").read_text())
    grades_doc = json.loads(Path(f"rubric/grades_{args.run_id}.json").read_text())
    manifest = json.loads(Path("results/runs.json").read_text())
    latency_lookup = {
        (r["provider"], r["case_id"]): r.get("latency_seconds")
        for r in manifest["runs"]
        if r["run_id"] == args.run_id
    }

    by_provider = defaultdict(list)
    for blind_id, g in grades_doc["grades"].items():
        meta = key_map[blind_id]
        row = {
            "blind_id": blind_id,
            "provider": meta["provider"],
            "case_id": meta["case_id"],
            "latency_s": latency_lookup.get((meta["provider"], meta["case_id"])),
            **g,
        }
        by_provider[meta["provider"]].append(row)

    summary = {}
    for provider, rows in sorted(by_provider.items()):
        rows.sort(key=lambda r: r["case_id"])
        print("=" * 78)
        print(f"PROVIDER: {provider.upper()} ({args.run_id})")
        print(f"{'Case':<6} {'BlindID':<10} {'Verdict':<22} {'TP':<4} {'Extra':<6} {'Dup':<5} {'FP':<4} {'Latency(s)'}")
        for r in rows:
            print(
                f"{r['case_id']:<6} {r['blind_id']:<10} {r['verdict']:<22} "
                f"{r['tp']:<4} {r['valid_extra']:<6} {r['dup']:<5} {r['fp']:<4} {r['latency_s']}"
            )
        latencies = [r["latency_s"] for r in rows if r["latency_s"] is not None]
        summary[provider] = {
            "cases_evaluated": len(rows),
            "code_bugs_caught_of_3": sum(1 for r in rows if r["case_id"] in {"01", "02", "03"} and r["tp"] >= 1),
            "total_tp": sum(r["tp"] for r in rows),
            "valid_extra_findings": sum(r["valid_extra"] for r in rows),
            "duplicates": sum(r["dup"] for r in rows),
            "false_positives": sum(r["fp"] for r in rows),
            "median_latency_s": round(sorted(latencies)[len(latencies) // 2], 2) if latencies else None,
        }

    out_path = Path(f"results/unblinded_{args.run_id}.json")
    out_path.write_text(json.dumps({"summary": summary, "details": dict(by_provider)}, indent=2) + "\n")
    print("\n=== AGGREGATE SUMMARY ===")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
