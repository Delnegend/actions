"""Tests for the gate-and-land action.

Exercises every branch of the state machine against a real bare git origin and
a stub `gh` CLI: clean tree (no-change), happy path (dispatch -> CI passes ->
fast-forward main + delete temp branch), stale base (main moved while CI ran ->
refuse to land untested code), CI failure (opens a PR, or updates an existing
open PR), workflow filename auto-detection (ci.yml vs ci.yaml), and missing
workflow / dispatch permission failure.
"""

from __future__ import annotations

import json
import pathlib
import subprocess

from harness import GitRepo, Results, check_action_metadata

# Stub `gh` CLI driven by a JSON state file at $GH_STUB_STATE.
GH_STUB = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys

state_path = pathlib.Path(os.environ["GH_STUB_STATE"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
state.setdefault("calls", []).append(args)


def save():
    state_path.write_text(json.dumps(state))


if args[:2] == ["workflow", "run"]:
    if state.get("fail_dispatch"):
        save()
        sys.stderr.write("HTTP 403: Resource not accessible by integration\\n")
        sys.exit(1)
    save()
    sys.exit(0)

if args[:1] == ["api"]:
    endpoint = args[1]
    if "/workflows/" in endpoint and "/runs?" in endpoint:
        # Return the run matching the current pushed head_sha on the branch.
        head_sha = state.get("pushed_sha", "")
        if not head_sha:
            # Read pushed branch head from bare origin.
            import subprocess
            branch = state.get("branch", "deps/automatic-ci")
            out = subprocess.run(
                ["git", "rev-parse", f"refs/heads/{branch}"],
                cwd=state["origin"],
                capture_output=True,
                text=True,
            )
            head_sha = out.stdout.strip()
        runs = []
        if not state.get("never_appear"):
            runs.append({
                "id": 999,
                "head_sha": head_sha,
                "html_url": "https://github.com/Delnegend/test/actions/runs/999",
            })
        save()
        print(json.dumps({"workflow_runs": runs}))
        sys.exit(0)

    if "/actions/runs/999" in endpoint:
        polls = state.get("polls_left", 0)
        if polls > 0:
            state["polls_left"] = polls - 1
            save()
            print(json.dumps({
                "id": 999,
                "status": "in_progress",
                "conclusion": None,
                "html_url": "https://github.com/Delnegend/test/actions/runs/999",
            }))
        else:
            save()
            print(json.dumps({
                "id": 999,
                "status": "completed",
                "conclusion": state.get("conclusion", "success"),
                "html_url": "https://github.com/Delnegend/test/actions/runs/999",
            }))
        sys.exit(0)

if args[:2] == ["label", "create"]:
    save()
    sys.exit(0)

if args[:2] == ["pr", "list"]:
    save()
    print(json.dumps(state.get("open_prs", [])))
    sys.exit(0)

if args[:2] == ["pr", "create"]:
    state.setdefault("created_prs", []).append(args)
    save()
    print("https://github.com/Delnegend/test/pull/42")
    sys.exit(0)

if args[:2] == ["pr", "edit"]:
    state.setdefault("edited_prs", []).append(args)
    save()
    sys.exit(0)

save()
sys.stderr.write(f"stub gh: unexpected args: {args}\\n")
sys.exit(2)
"""


def setup_repo(
    repo: GitRepo,
    *,
    ci_file: str | None = "ci.yml",
    dirty: bool = True,
    gh_state: dict | None = None,
) -> pathlib.Path:
    """Add a CI workflow file, optionally dirty a tracked file, and install stub gh."""
    if ci_file:
        wf_dir = repo.repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True, exist_ok=True)
        (wf_dir / ci_file).write_text("name: CI\non:\n  workflow_dispatch:\n")
        repo._git("add", "-A", cwd=repo.repo)
        repo._git("commit", "-qm", "add ci", cwd=repo.repo)
        repo._git("push", "-q", "origin", "main", cwd=repo.repo)

    if dirty:
        (repo.repo / "Cargo.toml").write_text('name = "x"\nversion = "1.2.4"\n')

    gh_path = repo.bin / "gh"
    gh_path.write_text(GH_STUB)
    gh_path.chmod(0o755)

    state_file = repo.work / "gh-state.json"
    state = {"origin": str(repo.origin), **(gh_state or {})}
    state_file.write_text(json.dumps(state))
    return state_file


def remote_head(origin: pathlib.Path, branch: str) -> str:
    out = subprocess.run(
        ["git", "rev-parse", f"refs/heads/{branch}"],
        cwd=origin,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip() if out.returncode == 0 else ""


def base_env(state_file: pathlib.Path, **extra: str) -> dict:
    return {
        "GITHUB_REPOSITORY": "Delnegend/test",
        "GH_TOKEN": "stub-token",
        "GH_STUB_STATE": str(state_file),
        "POLL_INTERVAL": "0.01",
        "APPEAR_TIMEOUT": "0.2",
        "RUN_TIMEOUT": "1",
        **extra,
    }


def run(results: Results) -> None:
    print("gate-and-land")
    script = check_action_metadata(results, "gate-and-land")

    # 1. Clean working tree -> no-change, zero gh calls.
    with GitRepo() as repo:
        state_file = setup_repo(repo, dirty=False)
        rc, _ = repo.run(script, **base_env(state_file))
        state = json.loads(state_file.read_text())
        results.assert_eq("clean tree -> exit 0", rc, 0)
        results.assert_eq("clean tree -> outcome=no-change", repo.outputs().get("outcome"), "no-change")
        results.assert_eq("clean tree -> zero gh calls", len(state.get("calls", [])), 0)

    # 2. Happy path: dispatches ci.yml, polls to success, fast-forwards main, deletes temp branch.
    with GitRepo() as repo:
        state_file = setup_repo(repo, gh_state={"polls_left": 1, "conclusion": "success"})
        before_main = remote_head(repo.origin, "main")
        rc, output = repo.run(script, **base_env(state_file))
        after_main = remote_head(repo.origin, "main")
        temp_branch = remote_head(repo.origin, "deps/automatic")
        staging_branch = remote_head(repo.origin, "deps/automatic-ci")
        author_email = subprocess.run(
            ["git", "log", "-1", "--format=%ae", "refs/heads/main"],
            cwd=repo.origin,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        results.assert_eq("happy path -> exit 0", rc, 0)
        results.assert_eq("happy path -> outcome=landed", repo.outputs().get("outcome"), "landed")
        results.assert_eq("happy path -> main advanced", after_main != before_main, True)
        results.assert_eq("happy path -> temp branch deleted", temp_branch, "")
        results.assert_eq("happy path -> staging branch deleted", staging_branch, "")
        results.assert_eq(
            "happy path -> official github-actions[bot] email",
            author_email,
            "41898282+github-actions[bot]@users.noreply.github.com",
        )
        results.assert_contains(
            "happy path -> run-url emitted",
            repo.outputs().get("run-url", ""),
            "actions/runs/999",
        )

    # 3. Auto-detects ci.yaml when ci.yml is absent.
    with GitRepo() as repo:
        state_file = setup_repo(repo, ci_file="ci.yaml", gh_state={"conclusion": "success"})
        rc, _ = repo.run(script, **base_env(state_file))
        state = json.loads(state_file.read_text())
        results.assert_eq("ci.yaml auto-detected -> exit 0", rc, 0)
        results.assert_eq(
            "ci.yaml auto-detected -> dispatched ci.yaml on staging branch",
            ["workflow", "run", "ci.yaml", "--ref", "deps/automatic-ci"] in state["calls"],
            True,
        )

    # 4. Base moved while CI ran -> refuses to push untested commit.
    with GitRepo() as repo:
        state_file = setup_repo(repo, gh_state={"conclusion": "success"})
        # Simulate another commit landing on origin/main right after checkout:
        # create a second clone and push to origin/main, while repo stays at old HEAD.
        other = repo.work / "other"
        subprocess.run(["git", "clone", "-q", "-b", "main", str(repo.origin), str(other)], check=True)
        subprocess.run(["git", "config", "user.email", "h@h"], cwd=other, check=True)
        subprocess.run(["git", "config", "user.name", "h"], cwd=other, check=True)
        (other / "README.md").write_text("concurrent commit\n")
        subprocess.run(["git", "add", "-A"], cwd=other, check=True)
        subprocess.run(["git", "commit", "-qm", "other"], cwd=other, check=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=other, check=True)
        moved_main = remote_head(repo.origin, "main")

        rc, output = repo.run(script, **base_env(state_file))
        results.assert_eq("stale base -> exit 0", rc, 0)
        results.assert_eq("stale base -> outcome=stale-base", repo.outputs().get("outcome"), "stale-base")
        results.assert_eq("stale base -> main untouched", remote_head(repo.origin, "main"), moved_main)
        results.assert_eq("stale base -> staging branch deleted", remote_head(repo.origin, "deps/automatic-ci"), "")

    # 5. CI failure with no existing PR -> creates failure PR with run link and exits non-zero.
    with GitRepo() as repo:
        state_file = setup_repo(repo, gh_state={"conclusion": "failure", "open_prs": []})
        before_main = remote_head(repo.origin, "main")
        rc, output = repo.run(script, **base_env(state_file))
        state = json.loads(state_file.read_text())
        results.assert_eq("ci failure -> exit non-zero", rc != 0, True)
        results.assert_eq("ci failure -> outcome=ci-failed", repo.outputs().get("outcome"), "ci-failed")
        results.assert_eq("ci failure -> main untouched", remote_head(repo.origin, "main"), before_main)
        results.assert_eq("ci failure -> failure branch pushed", remote_head(repo.origin, "deps/automatic") != "", True)
        results.assert_eq("ci failure -> staging branch deleted", remote_head(repo.origin, "deps/automatic-ci"), "")
        results.assert_eq("ci failure -> opened 1 PR", len(state.get("created_prs", [])), 1)
        results.assert_contains(
            "ci failure -> PR body links failed run",
            " ".join(state["created_prs"][0]),
            "actions/runs/999",
        )

    # 6. CI failure with an existing open PR -> edits PR instead of creating duplicate.
    with GitRepo() as repo:
        state_file = setup_repo(
            repo,
            gh_state={"conclusion": "failure", "open_prs": [{"number": 7}]},
        )
        rc, _ = repo.run(script, **base_env(state_file))
        state = json.loads(state_file.read_text())
        results.assert_eq("ci failure existing PR -> exit non-zero", rc != 0, True)
        results.assert_eq("ci failure existing PR -> no new PR", len(state.get("created_prs", [])), 0)
        results.assert_eq("ci failure existing PR -> edited PR #7", state["edited_prs"][0][2], "7")

    # 7. Missing actions: write permission -> fails loudly with actionable message.
    with GitRepo() as repo:
        state_file = setup_repo(repo, gh_state={"fail_dispatch": True})
        rc, output = repo.run(script, **base_env(state_file))
        results.assert_eq("dispatch 403 -> exit non-zero", rc != 0, True)
        results.assert_contains("dispatch 403 -> mentions actions: write", output, "actions: write")

    # 8. Missing CI workflow file -> fails fast before pushing.
    with GitRepo() as repo:
        state_file = setup_repo(repo, ci_file=None)
        rc, output = repo.run(script, **base_env(state_file))
        results.assert_eq("missing ci workflow -> exit non-zero", rc != 0, True)
        results.assert_contains("missing ci workflow -> explains fix", output, "ci-workflow")

    # 9. Recovery after a previous failure leaves the old PR branch untouched
    # during CI, then removes it once the new commit lands on main.
    with GitRepo() as repo:
        state_file = setup_repo(repo, gh_state={"conclusion": "success"})
        # Seed an existing remote failure branch from a prior failed run.
        repo._git("push", "-q", "origin", "HEAD:refs/heads/deps/automatic", cwd=repo.repo)
        old_pr_sha = remote_head(repo.origin, "deps/automatic")
        rc, _ = repo.run(script, **base_env(state_file))
        state = json.loads(state_file.read_text())
        results.assert_eq("recovery -> exit 0", rc, 0)
        results.assert_eq("recovery -> outcome=landed", repo.outputs().get("outcome"), "landed")
        results.assert_eq(
            "recovery -> dispatched on staging branch, not PR branch",
            ["workflow", "run", "ci.yml", "--ref", "deps/automatic-ci"] in state["calls"],
            True,
        )
        results.assert_eq("recovery -> old failure branch deleted", remote_head(repo.origin, "deps/automatic"), "")
        results.assert_eq("recovery -> staging branch deleted", remote_head(repo.origin, "deps/automatic-ci"), "")
        results.assert_eq("recovery -> main moved past old PR sha", remote_head(repo.origin, "main") != old_pr_sha, True)
