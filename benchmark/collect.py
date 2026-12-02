#!/usr/bin/env python3
"""
AI Code Review Collector
Fetches issue comments, PR reviews, inline diff comments, AND commit check-runs
from GitHub so quiet completions (0 findings) are cleanly distinguished from pending runs.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

MANIFEST_PATH = Path("results/runs.json")
RAW_DIR = Path("results/raw")
import re

RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

def safe_raw_dir(run_id: str) -> Path:
    if not RUN_ID_RE.match(run_id) or run_id in {".", ".."}:
        raise ValueError(f"Invalid --run-id {run_id!r}")
    base = RAW_DIR.resolve()
    target = (base / run_id).resolve()
    if target == base or base not in target.parents:
        raise ValueError(f"Unsafe run path for run_id {run_id!r}")
    return target

HUMAN_LOGINS = {"Syed-san"}

QUOTA_KEYWORDS = (
    "quota",
    "rate limit",
    "usage limit",
    "upgrade your plan",
    "trial has expired",
    "free limit",
    "credits exhausted",
)

SKIP_KEYWORDS = (
    "review skipped",
    "skipping review",
)


def gh_get(path: str, token: str, retries: int = 4) -> list[dict] | dict:
    sep = "&" if "?" in path else "?"
    url = f"https://api.github.com{path}{sep}per_page=100"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-review-benchmark-collector",
        },
    )
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if e.code in {429, 500, 502, 503, 504} and attempt < retries:
                wait = 2 ** attempt
                print(f"    [retry {attempt}/{retries}] HTTP {e.code} on {path}, waiting {wait}s...")
                time.sleep(wait)
                continue
            raise RuntimeError(f"GitHub API GET {path} failed ({e.code}): {err_body}") from e
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if attempt < retries:
                wait = 2 ** attempt
                print(f"    [retry {attempt}/{retries}] Network error ({e}) on {path}, waiting {wait}s...")
                time.sleep(wait)
                continue
            raise RuntimeError(f"GitHub API GET {path} failed after {retries} attempts: {e}") from e
    return []


def parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def classify_outcome(items: list[dict], check_runs: list[dict], run_opened_at: str = '') -> str:
    combined = "\n".join((item.get("body") or "").lower() for item in items)
    if any(k in combined for k in QUOTA_KEYWORDS):
        return "quota_stop"
    if any(k in combined for k in SKIP_KEYWORDS) and len(items) == 1:
        return "skipped"
    if len(items) == 1 and ("in progress" in combined or "reviewing..." in combined or "is running a deep review" in combined):
        return "pending"
    if items:
        return "completed"
    # No PR comments: check if a provider GitHub Check Run completed cleanly (quiet review)
    completed_checks = [cr for cr in check_runs if cr.get("status") == "completed" and (cr.get("completed_at") or "") >= (run_opened_at or "")]
    if completed_checks:
        return "completed_quiet"
    return "pending"


def collect_pr(run: dict, token: str) -> dict:
    repo = run["repo"]
    pr_num = run["pr_number"]
    head_sha = run["head_sha"]

    issue_comments = gh_get(f"/repos/{repo}/issues/{pr_num}/comments", token)
    reviews = gh_get(f"/repos/{repo}/pulls/{pr_num}/reviews", token)
    review_comments = gh_get(f"/repos/{repo}/pulls/{pr_num}/comments", token)
    checks_resp = gh_get(f"/repos/{repo}/commits/{head_sha}/check-runs", token)
    check_runs = checks_resp.get("check_runs", []) if isinstance(checks_resp, dict) else []

    normalized: list[dict] = []

    for c in issue_comments:
        login = (c.get("user") or {}).get("login", "unknown")
        if login in HUMAN_LOGINS:
            continue
        normalized.append(
            {
                "source": "issue_comment",
                "id": c["id"],
                "author": login,
                "created_at": c["created_at"],
                "updated_at": c.get("updated_at"),
                "path": None,
                "line": None,
                "state": None,
                "body": c.get("body", ""),
                "html_url": c.get("html_url"),
            }
        )

    for r in reviews:
        login = (r.get("user") or {}).get("login", "unknown")
        if login in HUMAN_LOGINS:
            continue
        body = (r.get("body") or "").strip()
        if not body and r.get("state") == "COMMENTED":
            continue
        normalized.append(
            {
                "source": "pr_review",
                "id": r["id"],
                "author": login,
                "created_at": r.get("submitted_at") or run["opened_at"],
                "updated_at": r.get("submitted_at"),
                "path": None,
                "line": None,
                "state": r.get("state"),
                "body": body,
                "html_url": r.get("html_url"),
            }
        )

    for rc in review_comments:
        login = (rc.get("user") or {}).get("login", "unknown")
        if login in HUMAN_LOGINS:
            continue
        normalized.append(
            {
                "source": "inline_review_comment",
                "id": rc["id"],
                "author": login,
                "created_at": rc["created_at"],
                "updated_at": rc.get("updated_at"),
                "path": rc.get("path"),
                "line": rc.get("line") or rc.get("original_line"),
                "state": None,
                "body": rc.get("body", ""),
                "html_url": rc.get("html_url"),
            }
        )

    normalized.sort(key=lambda x: x["created_at"])
    outcome = classify_outcome(normalized, check_runs, run.get('opened_at', ''))

    first_response_at = normalized[0]["created_at"] if normalized else None
    if not first_response_at and check_runs:
        completed_ts = [cr["completed_at"] for cr in check_runs if cr.get("completed_at")]
        if completed_ts:
            first_response_at = sorted(completed_ts)[0]

    latency_sec = None
    if first_response_at and run.get("opened_at"):
        latency_sec = round(
            (parse_iso(first_response_at) - parse_iso(run["opened_at"])).total_seconds(), 2
        )

    out_path = RAW_DIR / run["run_id"] / run["provider"] / f"case-{run['case_id']}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "run": run,
        "terminal_outcome": outcome,
        "first_response_at": first_response_at,
        "latency_seconds": latency_sec,
        "bot_logins": sorted({x["author"] for x in normalized}),
        "item_count": len(normalized),
        "items": normalized,
        "check_runs": [
            {
                "id": cr.get("id"),
                "name": cr.get("name"),
                "app": (cr.get("app") or {}).get("slug"),
                "status": cr.get("status"),
                "conclusion": cr.get("conclusion"),
                "started_at": cr.get("started_at"),
                "completed_at": cr.get("completed_at"),
                "html_url": cr.get("html_url"),
            }
            for cr in check_runs
        ],
        "raw_api": {
            "issue_comments": issue_comments,
            "reviews": reviews,
            "review_comments": review_comments,
            "check_runs": check_runs,
        },
    }
    out_path.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")

    run["status"] = outcome
    run["collected_at"] = snapshot["collected_at"]
    run["first_response_at"] = first_response_at
    run["latency_seconds"] = latency_sec
    run["bot_logins"] = snapshot["bot_logins"]
    run["item_count"] = len(normalized)
    run["raw_file"] = str(out_path)
    return run


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect AI PR reviews from GitHub")
    parser.add_argument("--run-id", default="run-01")
    parser.add_argument("--only-pending", action="store_true", help="Resume only incomplete PRs")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        sys.exit("Error: GITHUB_TOKEN environment variable is not set.")

    if not MANIFEST_PATH.exists():
        sys.exit(f"Error: {MANIFEST_PATH} not found. Run runner.py open-prs first.")

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    for run in manifest["runs"]:
        if run["run_id"] != args.run_id:
            continue
        if args.only_pending and run.get("status") in {"completed", "completed_quiet", "quota_stop", "skipped"}:
            continue
        updated = collect_pr(run, token)
        MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(
            f"  [{updated['status']:15s}] {updated['provider']:12s} | Case {updated['case_id']} "
            f"| items={updated['item_count']} | latency={updated['latency_seconds']}s"
        )
        time.sleep(0.8)


if __name__ == "__main__":
    main()
