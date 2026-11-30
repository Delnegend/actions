#!/usr/bin/env python3
"""Restore Cargo.lock registry packages downgraded by a cooldown-filtered cargo update.

When a security fix is fast-tracked past Cargo's publish-age gate, a later
plain `cargo update` can roll that crate backward to an older version that
satisfies the cooldown. This script compares HEAD:Cargo.lock against the
working tree's Cargo.lock and restores any downgraded registry crates with
CARGO_RESOLVER_INCOMPATIBLE_PUBLISH_AGE=allow while keeping all other upgrades.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib

SEMVER_RE = re.compile(r'^([0-9]+)\.([0-9]+)\.([0-9]+)(?:-([0-9A-Za-z.-]+))?(?:\+.*)?$')


def parse_semver(version: str):
    match = SEMVER_RE.fullmatch(version)
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    prerelease = match.group(4)
    if prerelease is None:
        return (major, minor, patch, 1, ())
    parts = tuple((0, int(part)) if part.isdigit() else (1, part) for part in prerelease.split('.'))
    return (major, minor, patch, 0, parts)


def compat_track(version: str):
    parsed = parse_semver(version)
    if parsed is None:
        return None
    major, minor = parsed[0], parsed[1]
    return (major,) if major > 0 else (0, minor)


def registry_buckets(lock_text: str) -> dict[tuple[str, str, tuple[int, ...]], set[str]]:
    data = tomllib.loads(lock_text)
    buckets: dict[tuple[str, str, tuple[int, ...]], set[str]] = {}
    for pkg in data.get('package', []):
        source = pkg.get('source', '')
        if not isinstance(source, str) or not source.startswith('registry+'):
            continue
        name = pkg.get('name')
        version = pkg.get('version')
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        track = compat_track(version)
        if track is None:
            continue
        buckets.setdefault((name, source, track), set()).add(version)
    return buckets


def registry_versions(lock_text: str) -> set[tuple[str, str]]:
    data = tomllib.loads(lock_text)
    present: set[tuple[str, str]] = set()
    for pkg in data.get('package', []):
        source = pkg.get('source', '')
        if isinstance(source, str) and source.startswith('registry+'):
            name, version = pkg.get('name'), pkg.get('version')
            if isinstance(name, str) and isinstance(version, str):
                present.add((name, version))
    return present


def find_downgrades(old_lock: str, new_lock: str) -> list[tuple[str, str, str]]:
    old_buckets = registry_buckets(old_lock)
    new_buckets = registry_buckets(new_lock)
    downgrades: list[tuple[str, str, str]] = []
    for key, old_versions in sorted(old_buckets.items()):
        new_versions = new_buckets.get(key)
        if not new_versions or len(old_versions) != 1 or len(new_versions) != 1:
            continue
        old_ver = next(iter(old_versions))
        new_ver = next(iter(new_versions))
        old_parsed = parse_semver(old_ver)
        new_parsed = parse_semver(new_ver)
        if old_parsed is not None and new_parsed is not None and new_parsed < old_parsed:
            downgrades.append((key[0], new_ver, old_ver))
    return downgrades


def restore_downgrades(root: Path, runner=subprocess.run) -> list[tuple[str, str, str]]:
    lock_path = root / 'Cargo.lock'
    if not lock_path.is_file():
        return []
    head = subprocess.run(
        ['git', '-C', str(root), 'show', 'HEAD:Cargo.lock'],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if head.returncode != 0:
        return []

    downgrades = find_downgrades(head.stdout, lock_path.read_text())
    if not downgrades:
        return []

    env = os.environ.copy()
    env['CARGO_RESOLVER_INCOMPATIBLE_PUBLISH_AGE'] = 'allow'
    restored: list[tuple[str, str, str]] = []
    for name, new_ver, old_ver in downgrades:
        if (name, new_ver) not in registry_versions(lock_path.read_text()):
            continue
        runner(
            ['cargo', 'update', '-p', f'{name}@{new_ver}', '--precise', old_ver],
            cwd=str(root),
            check=True,
            env=env,
        )
        print(f'::notice::Restored {name} {new_ver} -> {old_ver} (prevented cooldown downgrade)')
        restored.append((name, new_ver, old_ver))
    return restored


def main() -> int:
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd()
    restore_downgrades(root)
    return 0


if __name__ == '__main__':
    sys.exit(main())
