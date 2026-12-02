#!/usr/bin/env python3
"""
Blinded Review Exporter
Anonymizes collected AI reviews by stripping provider names, repo slugs, and bot logins,
assigning deterministic blind IDs (BLIND-01..N) so grading is unbiased.
"""

import argparse
import json
import random
import re
from pathlib import Path

MANIFEST_PATH = Path("results/runs.json")
OUT_DIR = Path("results")


def redact_provider(text: str) -> str:
    patterns = [
        (r"coderabbitai|coderabbit|code rabbit", "[REDACTED_PROVIDER]"),
        (r"prooflinedev|proofline", "[REDACTED_PROVIDER]"),
        (r"bench-coderabbit|bench-proofline", "bench-[REDACTED]"),
    ]
    cleaned = text
    for pat, repl in patterns:
        cleaned = re.sub(pat, repl, cleaned, flags=re.IGNORECASE)
    return cleaned


def main() -> None:
    parser = argparse.ArgumentParser(description="Export anonymized reviews for blind grading")
    parser.add_argument("--run-id", default="run-01")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    runs = [r for r in manifest["runs"] if r["run_id"] == args.run_id]

    rng = random.Random(args.seed)
    shuffled = list(runs)
    rng.shuffle(shuffled)

    blind_items = []
    key_map = {}

    for idx, run in enumerate(shuffled, start=1):
        blind_id = f"BLIND-{idx:02d}"
        raw_snap = json.loads(Path(run["raw_file"]).read_text(encoding="utf-8"))
        comments = []
        for item in raw_snap.get("items", []):
            comments.append(
                {
                    "source": item["source"],
                    "path": item["path"],
                    "line": item["line"],
                    "body": redact_provider(item["body"]),
                }
            )
        blind_items.append(
            {
                "blind_id": blind_id,
                "case_id": run["case_id"],
                "context_condition": run["context_condition"],
                "terminal_outcome": raw_snap["terminal_outcome"],
                "comment_count": len(comments),
                "comments": comments,
            }
        )
        key_map[blind_id] = {
            "provider": run["provider"],
            "case_id": run["case_id"],
            "pr_url": run["pr_url"],
            "raw_file": run["raw_file"],
        }

    packet_path = OUT_DIR / f"blind_packet_{args.run_id}.json"
    key_path = OUT_DIR / f"blind_key_{args.run_id}.json"
    packet_path.write_text(json.dumps(blind_items, indent=2) + "\n", encoding="utf-8")
    key_path.write_text(json.dumps(key_map, indent=2) + "\n", encoding="utf-8")

    # Sort printout by case_id (while keeping provider hidden!) so we can inspect case-by-case
    for entry in sorted(blind_items, key=lambda x: (x["case_id"], x["blind_id"])):
        print("=" * 72)
        print(f"{entry['blind_id']} | Case {entry['case_id']} | outcome={entry['terminal_outcome']} | comments={entry['comment_count']}")
        if not entry["comments"]:
            print("  (No comments posted — quiet review)")
        for i, c in enumerate(entry["comments"], 1):
            loc = f"{c['path']}:{c['line']}" if c["path"] else "PR-level"
            print(f"\n  --- Comment {i} [{c['source']} | {loc}] ---")
            print(c["body"].strip())


if __name__ == "__main__":
    main()
