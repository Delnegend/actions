#!/usr/bin/env python3
"""Gate an automated update on CI via workflow_dispatch, then land it on main.

Avoids GitHub's permanent approval gate on GITHUB_TOKEN-created pull requests:
updates are pushed to a temporary branch, CI is dispatched directly with
`workflow_dispatch` (which GITHUB_TOKEN can run without manual approval), and
the verified commit is fast-forwarded onto the base branch once CI passes. A
pull request is opened (or updated) only when CI fails.

Environment, set by the `gate-and-land` action wrapper:

    BRANCH              temporary branch name (default: deps/automatic)
    BASE                target branch to land on (default: main)
    COMMIT_MESSAGE      commit message for the automated update
    CI_WORKFLOW         workflow filename to dispatch (auto-detects ci.yml/ci.yaml)
    PR_TITLE            failure PR title (defaults to COMMIT_MESSAGE)
    PR_BODY             failure PR body (failed CI run URL is appended)
    PR_LABEL            label applied to failure PR (empty to skip)
    GITHUB_REPOSITORY   owner/repo for GitHub API calls
    GH_TOKEN            token for gh CLI calls

Internal timing overrides (for tests):

    POLL_INTERVAL       seconds between polls (default: 10)
    APPEAR_TIMEOUT      seconds to wait for dispatched run to appear (default: 120)
    RUN_TIMEOUT         seconds to wait for CI run to finish (default: 2400)

Results are appended to $GITHUB_OUTPUT.
"""

import json
import os
import pathlib
import subprocess
import sys
import time

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def env(name, default=""):
    return os.environ.get(name, default)


def emit(**pairs):
    """Append step outputs the way the runner expects them."""
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        for key, value in pairs.items():
            f.write(f"{key}={value}\n")


def fail(message):
    print(f"::error::{message}")
    sys.exit(1)


def git(*args):
    """Run git, capturing stdout for parsing and letting stderr reach the log."""
    return subprocess.run(["git", *args], check=True, text=True, stdout=subprocess.PIPE)


def git_ok(*args):
    """True when git exits zero."""
    return subprocess.run(["git", *args], capture_output=True).returncode == 0


def gh(*args):
    """Run gh, capturing stdout and letting stderr reach the log on failure."""
    return subprocess.run(
        ["gh", *args], check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def detect_ci_workflow():
    """Return the CI workflow filename, auto-detecting ci.yml or ci.yaml."""
    configured = env("CI_WORKFLOW").strip()
    if configured:
        return configured
    for candidate in ("ci.yml", "ci.yaml"):
        if (pathlib.Path(".github/workflows") / candidate).is_file():
            return candidate
    fail(
        "no .github/workflows/ci.yml or .github/workflows/ci.yaml found; "
        "pass ci-workflow explicitly."
    )


def has_changes():
    """True when tracked files have staged or unstaged modifications."""
    return not (git_ok("diff", "--quiet") and git_ok("diff", "--cached", "--quiet"))


def wait_for_run(repo, workflow, branch, commit_sha, appear_timeout, poll_interval):
    """Poll until the workflow_dispatch run for commit_sha appears."""
    deadline = time.monotonic() + appear_timeout
    endpoint = (
        f"repos/{repo}/actions/workflows/{workflow}/runs"
        f"?branch={branch}&event=workflow_dispatch&per_page=10"
    )
    while True:
        try:
            out = gh("api", endpoint).stdout
            runs = json.loads(out).get("workflow_runs", [])
        except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
            fail(f"failed to query workflow runs for {workflow}: {e}")
        for run in runs:
            if run.get("head_sha") == commit_sha:
                return run["id"], run.get("html_url", "")
        if time.monotonic() >= deadline:
            fail(
                f"timed out after {appear_timeout}s waiting for {workflow} "
                f"workflow_dispatch run on {branch} ({commit_sha[:7]})."
            )
        time.sleep(poll_interval)


def wait_for_completion(repo, run_id, run_timeout, poll_interval):
    """Poll until the workflow run finishes and return (conclusion, html_url)."""
    deadline = time.monotonic() + run_timeout
    endpoint = f"repos/{repo}/actions/runs/{run_id}"
    while True:
        try:
            data = json.loads(gh("api", endpoint).stdout)
        except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
            fail(f"failed to query run {run_id}: {e}")
        if data.get("status") == "completed":
            return data.get("conclusion") or "unknown", data.get("html_url", "")
        if time.monotonic() >= deadline:
            fail(
                f"timed out after {run_timeout}s waiting for CI run {run_id} "
                f"({data.get('html_url', '')})."
            )
        time.sleep(poll_interval)


def open_or_update_failure_pr(base, branch, title, body, label, conclusion, run_url):
    """Open a PR for manual review when CI fails, or update the existing one."""
    if label:
        subprocess.run(
            [
                "gh",
                "label",
                "create",
                label,
                "--force",
                "--color",
                "0366d6",
                "--description",
                "Dependency updates",
            ],
            check=False,
        )

    status_line = f"CI failed (`{conclusion}`): {run_url}" if run_url else f"CI failed (`{conclusion}`)."
    full_body = f"{body.rstrip()}\n\n{status_line}\n" if body.strip() else f"{status_line}\n"

    existing = json.loads(
        gh(
            "pr",
            "list",
            "--state",
            "open",
            "--base",
            base,
            "--head",
            branch,
            "--json",
            "number",
        ).stdout
    )
    if existing:
        number = str(existing[0]["number"])
        gh("pr", "edit", number, "--title", title, "--body", full_body)
        print(f"Updated open PR #{number} with failed CI run.")
        return

    cmd = [
        "pr",
        "create",
        "--base",
        base,
        "--head",
        branch,
        "--title",
        title,
        "--body",
        full_body,
    ]
    if label:
        cmd.extend(["--label", label])
    gh(*cmd)
    print(f"Opened failure PR from {branch} to {base}.")


def main():
    if not has_changes():
        print("No tracked changes to land.")
        emit(outcome="no-change", **{"run-url": ""})
        return

    branch = env("BRANCH", "deps/automatic").strip() or "deps/automatic"
    base = env("BASE", "main").strip() or "main"
    commit_message = env("COMMIT_MESSAGE", "chore(deps): upgrade dependencies").strip()
    pr_title = env("PR_TITLE").strip() or commit_message
    pr_body = env(
        "PR_BODY",
        "Automated daily upgrade. Versions published within the cooldown period were filtered out by the package manager.",
    )
    pr_label = env("PR_LABEL", "dependencies").strip()
    repo = env("GITHUB_REPOSITORY").strip()
    if not repo:
        fail("GITHUB_REPOSITORY is not set.")

    ci_workflow = detect_ci_workflow()
    poll_interval = float(env("POLL_INTERVAL", "10"))
    appear_timeout = float(env("APPEAR_TIMEOUT", "120"))
    run_timeout = float(env("RUN_TIMEOUT", "2400"))

    # Gate CI on a staging branch that never has an open pull request. Pushing
    # directly to `branch` while an earlier failure PR is still open triggers a
    # `pull_request` run held in `action_required`, which GitHub flips to a
    # 0-job `failure` check suite on the landed commit once the PR closes.
    staging_branch = f"{branch}-ci"
    base_sha = git("rev-parse", "HEAD").stdout.strip()

    git("config", "user.name", BOT_NAME)
    git("config", "user.email", BOT_EMAIL)
    git("checkout", "-B", staging_branch)
    git("add", "-u")
    if git_ok("diff", "--staged", "--quiet"):
        print("No staged changes to land.")
        emit(outcome="no-change", **{"run-url": ""})
        return

    git("commit", "-m", commit_message)
    commit_sha = git("rev-parse", "HEAD").stdout.strip()
    git("push", "--force", "origin", f"HEAD:refs/heads/{staging_branch}")
    print(f"Pushed {commit_sha[:7]} to {staging_branch}; dispatching {ci_workflow}.")

    try:
        gh("workflow", "run", ci_workflow, "--ref", staging_branch)
    except subprocess.CalledProcessError as e:
        subprocess.run(["git", "push", "origin", "--delete", staging_branch], check=False)
        detail = e.stderr.strip() or e.stdout.strip()
        fail(
            f"failed to dispatch {ci_workflow} on {staging_branch} ({detail}); "
            "verify the caller grants 'actions: write' and the CI workflow "
            "defines on.workflow_dispatch."
        )

    run_id, run_url = wait_for_run(
        repo, ci_workflow, staging_branch, commit_sha, appear_timeout, poll_interval
    )
    print(f"Watching CI run {run_id}: {run_url}")
    conclusion, final_url = wait_for_completion(repo, run_id, run_timeout, poll_interval)
    run_url = final_url or run_url

    if conclusion != "success":
        git("push", "--force", "origin", f"{commit_sha}:refs/heads/{branch}")
        subprocess.run(["git", "push", "origin", "--delete", staging_branch], check=False)
        open_or_update_failure_pr(
            base, branch, pr_title, pr_body, pr_label, conclusion, run_url
        )
        emit(outcome="ci-failed", **{"run-url": run_url})
        fail(
            f"CI finished with '{conclusion}' for {branch}; "
            f"opened/updated PR for manual review ({run_url})."
        )

    git("fetch", "--depth=1", "origin", f"refs/heads/{base}")
    remote_base = git("rev-parse", "FETCH_HEAD").stdout.strip()
    if remote_base != base_sha:
        subprocess.run(["git", "push", "origin", "--delete", staging_branch], check=False)
        print(
            f"::notice::Base branch '{base}' moved ({base_sha[:7]} -> {remote_base[:7]}) "
            "while CI ran; skipping push so the next run can re-test cleanly."
        )
        emit(outcome="stale-base", **{"run-url": run_url})
        return

    git("push", "origin", f"{commit_sha}:refs/heads/{base}")
    subprocess.run(["git", "push", "origin", "--delete", staging_branch], check=False)
    subprocess.run(["git", "push", "origin", "--delete", branch], check=False)
    print(f"CI passed ({run_url}); landed {commit_sha[:7]} on {base}.")
    emit(outcome="landed", **{"run-url": run_url})


if __name__ == "__main__":
    main()
