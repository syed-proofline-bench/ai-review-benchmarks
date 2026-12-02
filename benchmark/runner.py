#!/usr/bin/env python3
"""
AI Code Review Benchmark Runner
Creates isolated private sandbox repos per provider, pushes pinned pilot/* commits,
opens identical PRs, and logs full provenance (SHAs, timestamps, URLs) for auditing.
"""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ORG = "syed-proofline-bench"
CASES_DIR = Path("cases")
MANIFEST_PATH = Path("results/runs.json")
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_run_id(run_id: str) -> str:
    if not RUN_ID_PATTERN.match(run_id) or run_id in {".", ".."}:
        raise ValueError(f"Invalid --run-id {run_id!r}: must match ^[A-Za-z0-9._-]+$")
    return run_id


def gh_api(method: str, path: str, token: str, payload: dict | None = None) -> dict:
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "ai-review-benchmark-runner",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API {method} {path} failed ({e.code}): {err_body}") from e


def run_git(args: list[str], token: str | None = None) -> str:
    env = os.environ.copy()
    askpass_path: str | None = None
    try:
        if token is not None:
            fd, askpass_path = tempfile.mkstemp(prefix="git-askpass-", suffix=".sh")
            os.chmod(askpass_path, stat.S_IRWXU)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write('#!/bin/sh\necho "$BENCH_GIT_TOKEN"\n')
            env["BENCH_GIT_TOKEN"] = token
            env["GIT_ASKPASS"] = askpass_path
            env["GIT_TERMINAL_PROMPT"] = "0"
        res = subprocess.run(["git", *args], check=True, capture_output=True, text=True, env=env)
        return res.stdout.strip()
    finally:
        if askpass_path and os.path.exists(askpass_path):
            os.unlink(askpass_path)


def load_manifest() -> dict:
    if MANIFEST_PATH.exists():
        return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return {"org": ORG, "runs": []}


def save_manifest(manifest: dict) -> None:
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def read_case_metadata(case_id: str) -> tuple[str, str]:
    case_dir = CASES_DIR / case_id
    title = f"Case {case_id}: Proposed change"
    body = f"Automated benchmark PR for case {case_id}."

    for fname in ("pr.md", "description.md", "README.md", "prompt.md"):
        fpath = case_dir / fname
        if fpath.exists():
            lines = [line.strip() for line in fpath.read_text(encoding="utf-8").splitlines()]
            non_empty = [line for line in lines if line]
            if non_empty:
                title = non_empty[0].lstrip("#").strip()
                body = "\n".join(lines[1:]).strip() or body
            break
    return title, body


def ensure_repo(org: str, repo_name: str, token: str) -> None:
    try:
        existing = gh_api("GET", f"/repos/{org}/{repo_name}", token)
        if not existing.get("private"):
            print(f"  [warn] Repo {org}/{repo_name} exists with private={existing.get('private')} (expected private=True).")
        else:
            print(f"  [ok] Private repo {org}/{repo_name} already exists.")
    except RuntimeError:
        gh_api(
            "POST",
            f"/orgs/{org}/repos",
            token,
            {
                "name": repo_name,
                "private": True,
                "auto_init": False,
                "description": f"Isolated benchmark sandbox for {repo_name}",
            },
        )
        print(f"  [created] Private repo {org}/{repo_name}")


def cmd_setup(providers: list[str], cases: list[str], token: str) -> None:
    for provider in providers:
        repo_name = f"bench-{provider}"
        print(f"\n==> Setting up isolated repo for provider: {provider}")
        ensure_repo(ORG, repo_name, token)

        remote_url = f"https://x-access-token@github.com/{ORG}/{repo_name}.git"
        print("  Pushing upstream/pilot/base -> main ...")
        run_git(["push", "--force", remote_url, "refs/remotes/upstream/pilot/base:refs/heads/main"], token=token)

        for case_id in cases:
            branch = f"case-{case_id}"
            print(f"  Pushing upstream/pilot/{case_id} -> {branch} ...")
            run_git(
                ["push", "--force", remote_url, f"refs/remotes/upstream/pilot/{case_id}:refs/heads/{branch}"],
                token=token,
            )
    print("\nSetup complete! Next: restrict each GitHub App to its own bench-<provider> repo, then run `open-prs`.")


def cmd_open_prs(providers: list[str], cases: list[str], token: str, run_id: str) -> None:
    validate_run_id(run_id)
    manifest = load_manifest()
    base_sha = run_git(["rev-parse", "upstream/pilot/base"])

    for provider in providers:
        repo_name = f"bench-{provider}"
        remote_url = f"https://x-access-token@github.com/{ORG}/{repo_name}.git"
        print(f"\n==> Opening PRs in {ORG}/{repo_name}")
        for case_id in cases:
            branch = f"case-{case_id}" if run_id == "run-01" else f"case-{case_id}-{run_id}"
            head_sha = run_git(["rev-parse", f"upstream/pilot/{case_id}"])

            already = any(
                r["run_id"] == run_id and r["provider"] == provider and r["case_id"] == case_id
                for r in manifest["runs"]
            )
            if already:
                print(f"  [skip] {provider} / case {case_id} already recorded in {run_id}")
                continue

            if run_id != "run-01":
                run_git(
                    ["push", "--force", remote_url, f"refs/remotes/upstream/pilot/{case_id}:refs/heads/{branch}"],
                    token=token,
                )

            title, body = read_case_metadata(case_id)
            pr = gh_api(
                "POST",
                f"/repos/{ORG}/{repo_name}/pulls",
                token,
                {"title": title, "body": body, "head": branch, "base": "main"},
            )
            record = {
                "run_id": run_id,
                "provider": provider,
                "repo": f"{ORG}/{repo_name}",
                "case_id": case_id,
                "context_condition": "code-only",
                "base_sha": base_sha,
                "head_sha": head_sha,
                "pr_number": pr["number"],
                "pr_url": pr["html_url"],
                "opened_at": datetime.now(timezone.utc).isoformat(),
                "status": "opened",
            }
            manifest["runs"].append(record)
            save_manifest(manifest)
            print(f"  [opened] Case {case_id} -> PR #{pr['number']} ({pr['html_url']})")
            time.sleep(1.5)


def main() -> None:
    parser = argparse.ArgumentParser(description="Isolated AI Code Review Benchmark Runner")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_setup = sub.add_parser("setup", help="Create isolated private repos and push pinned pilot/* branches")
    p_setup.add_argument("--providers", nargs="+", required=True, help="e.g. proofline coderabbit")
    p_setup.add_argument("--cases", nargs="+", default=[f"{i:02d}" for i in range(1, 9)])

    p_open = sub.add_parser("open-prs", help="Open identical PRs across provider repos")
    p_open.add_argument("--providers", nargs="+", required=True)
    p_open.add_argument("--cases", nargs="+", default=[f"{i:02d}" for i in range(1, 9)])
    p_open.add_argument("--run-id", default="run-01")

    args = parser.parse_args()
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        sys.exit("Error: GITHUB_TOKEN environment variable is not set.")

    try:
        if args.cmd == "setup":
            cmd_setup(args.providers, args.cases, token)
        elif args.cmd == "open-prs":
            cmd_open_prs(args.providers, args.cases, token, args.run_id)
    except ValueError as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()
