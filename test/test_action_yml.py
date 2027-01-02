"""Reject ``${{`` inside a composite action's ``run:`` script.

The runner expands expressions anywhere in a ``run:`` value, so a stray
``${{`` (say, from a Python f-string) stops the whole action from loading.
actionlint does not lint action.yml files, so this is the only guard.
Pass values through ``env:`` instead.
"""

from __future__ import annotations

import re

from harness import REPO_ROOT, Results

RUN_KEY = re.compile(r"^(\s*(?:- )?)run:\s*(.*)$")


def expressions_in_run(text: str) -> list:
    """Line numbers inside ``run:`` values that contain ``${{``."""
    found = []
    run_indent = None
    for number, line in enumerate(text.splitlines(), 1):
        if run_indent is not None:
            if line.strip() and len(line) - len(line.lstrip()) <= run_indent:
                run_indent = None
            elif "${{" in line:
                found.append(number)
        if run_indent is None and (match := RUN_KEY.match(line)):
            run_indent = len(match[1])
            if "${{" in match[2]:
                found.append(number)
    return found


def run(results: Results) -> None:
    print("action.yml")
    actions = sorted(REPO_ROOT.glob("*/action.yml"))
    if not actions:
        results.fatal("no action.yml found")
    for action in actions:
        name = action.parent.name
        lines = expressions_in_run(action.read_text())
        results.assert_eq(f"{name}: no expression in run: (lines)", lines, [])
