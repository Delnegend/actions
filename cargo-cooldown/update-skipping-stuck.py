#!/usr/bin/env python3
"""Upgrade Cargo.lock while leaving cooldown-stuck crates at their locked version.

A plain `cargo update` re-resolves the whole graph and aborts if any requirement
cannot be met under the publish-age cooldown. That happens when a fast-tracked
crate is the only usable version: its older releases are yanked and the newer one
is still too new. `cargo update -p a -p b ...` re-resolves only the named crates
and leaves every other lock entry alone, so this script names every registry
crate except the ones cargo reports as stuck, and retries until cargo succeeds.
"""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys
import tomllib

MAX_ROUNDS = 20
REQUIREMENT_RE = re.compile(r'failed to select a version for the requirement `([^\s`]+) =')
REQUIRED_BY_RE = re.compile(r'required by package `([^\s`]+) ')


def registry_packages(lock_text: str) -> list[tuple[str, str]]:
    data = tomllib.loads(lock_text)
    found = set()
    for pkg in data.get('package', []):
        source, name, version = pkg.get('source', ''), pkg.get('name'), pkg.get('version')
        if (
            isinstance(source, str)
            and source.startswith('registry+')
            and isinstance(name, str)
            and isinstance(version, str)
        ):
            found.add((name, version))
    return sorted(found)


def stuck_crates(stderr: str) -> list[str]:
    """Crates named by cargo's 'failed to select a version' error, requirement first."""
    return REQUIREMENT_RE.findall(stderr) + REQUIRED_BY_RE.findall(stderr)


def update_skipping_stuck(root: Path, runner=subprocess.run) -> tuple[bool, list[str]]:
    lock_path = root / 'Cargo.lock'
    if not lock_path.is_file():
        return False, []
    packages = registry_packages(lock_path.read_text())
    names = {name for name, _ in packages}
    skipped: list[str] = []
    for _ in range(MAX_ROUNDS):
        # name@version, because a crate locked at two versions is ambiguous by name.
        args = [arg for name, version in packages if name not in skipped for arg in ('-p', f'{name}@{version}')]
        if not args:
            return True, skipped
        result = runner(
            ['cargo', 'update', *args],
            cwd=str(root),
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode == 0:
            return True, skipped
        new = [name for name in stuck_crates(result.stderr) if name not in skipped and name in names]
        if not new:
            sys.stderr.write(result.stderr)
            return False, skipped
        skipped.append(new[0])
    return False, skipped


def main() -> int:
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd()
    ok, skipped = update_skipping_stuck(root)
    if skipped:
        print(f'::warning::Kept {len(skipped)} crate(s) at their locked version because the cooldown leaves no usable newer one: {", ".join(skipped)}')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
