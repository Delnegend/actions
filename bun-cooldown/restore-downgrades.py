#!/usr/bin/env python3
"""Restore bun.lock registry packages downgraded by a cooldown-filtered bun update.

When a security fix is fast-tracked past Bun's publish-age gate, a later
plain `bun update` can roll that package backward to an older version that
satisfies `minimumReleaseAge`. This script compares HEAD's `bun.lock` against
the working tree's `bun.lock`, merges any existing `minimumReleaseAgeExcludes`
from `bunfig.toml` with exact `name@version` entries for downgraded packages,
resets tracked Bun manifests/lockfile in the working directory to HEAD, and
re-runs `bun update` so fast-tracked fixes stay locked while all other
cooldown-compliant upgrades still land.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib

SEMVER_RE = re.compile(r'^([0-9]+)\.([0-9]+)\.([0-9]+)(?:-([0-9A-Za-z.-]+))?(?:\+.*)?$')
MAX_RESTORE_PASSES = 3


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


def strip_jsonc(text: str) -> str:
    """Strip JSONC comments and trailing commas without touching string contents."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == '\\' and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == '/' and i + 1 < n and text[i + 1] == '/':
            i += 2
            while i < n and text[i] not in '\r\n':
                i += 1
        elif ch == '/' and i + 1 < n and text[i + 1] == '*':
            i += 2
            while i + 1 < n and not (text[i] == '*' and text[i + 1] == '/'):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1

    no_comments = ''.join(out)
    res: list[str] = []
    i = 0
    n = len(no_comments)
    in_str = False
    while i < n:
        ch = no_comments[i]
        if in_str:
            res.append(ch)
            if ch == '\\' and i + 1 < n:
                res.append(no_comments[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            res.append(ch)
            i += 1
        elif ch == ',':
            j = i + 1
            while j < n and no_comments[j] in ' \t\r\n':
                j += 1
            if j < n and no_comments[j] in '}]':
                i += 1
                continue
            res.append(ch)
            i += 1
        else:
            res.append(ch)
            i += 1
    return ''.join(res)


def parse_registry_spec(spec: str) -> tuple[str, str] | None:
    """Parse `<name>@<semver>` from a bun.lock package tuple's first element."""
    at = spec.find('@', 1)
    if at <= 0:
        return None
    name = spec[:at]
    version = spec[at + 1 :]
    if parse_semver(version) is None:
        return None
    return (name, version)


def registry_entries(lock_text: str) -> dict[str, tuple[str, str]]:
    """Map each bun.lock package key to `(name, version)` for registry packages."""
    data = json.loads(strip_jsonc(lock_text))
    packages = data.get('packages')
    if not isinstance(packages, dict):
        return {}
    entries: dict[str, tuple[str, str]] = {}
    for key, value in packages.items():
        if not isinstance(key, str) or not isinstance(value, list) or len(value) < 4:
            continue
        spec = value[0]
        if not isinstance(spec, str):
            continue
        parsed = parse_registry_spec(spec)
        if parsed is None:
            continue
        entries[key] = parsed
    return entries


def find_downgrades(old_lock: str, new_lock: str) -> list[tuple[str, str, str]]:
    """Return sorted unique `(name, new_ver, old_ver)` tuples rolled backward."""
    old_entries = registry_entries(old_lock)
    new_entries = registry_entries(new_lock)
    seen: set[tuple[str, str, str]] = set()
    for key, (old_name, old_ver) in old_entries.items():
        new_item = new_entries.get(key)
        if new_item is None:
            continue
        new_name, new_ver = new_item
        if new_name != old_name:
            continue
        if compat_track(old_ver) != compat_track(new_ver):
            continue
        old_parsed = parse_semver(old_ver)
        new_parsed = parse_semver(new_ver)
        if old_parsed is not None and new_parsed is not None and new_parsed < old_parsed:
            seen.add((old_name, new_ver, old_ver))
    return sorted(seen)


def read_bunfig_excludes(workdir: Path, repo_root: Path) -> list[str]:
    """Read `[install] minimumReleaseAgeExcludes` from the nearest bunfig.toml."""
    current = workdir.resolve()
    stop = repo_root.resolve()
    while True:
        candidate = current / 'bunfig.toml'
        if candidate.is_file():
            data = tomllib.loads(candidate.read_text())
            install = data.get('install')
            if isinstance(install, dict):
                excludes = install.get('minimumReleaseAgeExcludes')
                if isinstance(excludes, list):
                    return [item for item in excludes if isinstance(item, str) and item]
            return []
        if current == stop or current.parent == current:
            return []
        current = current.parent


def git_repo_root(workdir: Path) -> Path | None:
    res = subprocess.run(
        ['git', '-C', str(workdir), 'rev-parse', '--show-toplevel'],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if res.returncode != 0:
        return None
    return Path(res.stdout.strip()).resolve()


def tracked_bun_files(repo_root: Path, workdir: Path, rel_lock: str) -> list[str]:
    """Return tracked `bun.lock` and `package.json` paths under `workdir`."""
    rel_dir = workdir.resolve().relative_to(repo_root).as_posix()
    pathspec = ['.'] if rel_dir == '.' else [rel_dir]
    res = subprocess.run(
        ['git', '-C', str(repo_root), 'ls-files', '--', *pathspec],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    files = {rel_lock}
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            if line and Path(line).name == 'package.json':
                files.add(line)
    return sorted(files)


def merge_excludes(base: list[str], extra: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for item in [*base, *extra]:
        if item and item not in seen:
            seen.add(item)
            merged.append(item)
    return merged


def restore_downgrades(workdir: Path, runner=subprocess.run) -> list[tuple[str, str, str]]:
    workdir = workdir.resolve()
    lock_path = workdir / 'bun.lock'
    if not lock_path.is_file():
        return []

    repo_root = git_repo_root(workdir)
    if repo_root is None:
        return []

    rel_lock = lock_path.relative_to(repo_root).as_posix()
    head = subprocess.run(
        ['git', '-C', str(repo_root), 'show', f'HEAD:{rel_lock}'],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if head.returncode != 0:
        return []

    old_lock = head.stdout
    initial_downgrades = find_downgrades(old_lock, lock_path.read_text())
    if not initial_downgrades:
        return []

    base_excludes = read_bunfig_excludes(workdir, repo_root)
    reset_paths = tracked_bun_files(repo_root, workdir, rel_lock)
    extra_excludes: list[str] = []
    seen_downgrades: dict[tuple[str, str], str] = {}

    current_downgrades = initial_downgrades
    for _ in range(MAX_RESTORE_PASSES):
        new_specs: list[str] = []
        for name, new_ver, old_ver in current_downgrades:
            seen_downgrades.setdefault((name, old_ver), new_ver)
            spec = f'{name}@{old_ver}'
            if spec not in extra_excludes:
                new_specs.append(spec)
        if not new_specs:
            break
        extra_excludes.extend(new_specs)

        subprocess.run(
            ['git', '-C', str(repo_root), 'checkout', 'HEAD', '--', *reset_paths],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        excludes = merge_excludes(base_excludes, extra_excludes)
        cmd = ['bun', 'update', f'--minimum-release-age-excludes={",".join(excludes)}']
        runner(cmd, cwd=str(workdir), check=True)

        current_downgrades = find_downgrades(old_lock, lock_path.read_text())
        if not current_downgrades:
            break

    final_downgrades = {(name, old_ver) for name, _, old_ver in find_downgrades(old_lock, lock_path.read_text())}
    restored: list[tuple[str, str, str]] = []
    for (name, old_ver), new_ver in sorted(seen_downgrades.items()):
        if (name, old_ver) not in final_downgrades:
            print(f'::notice::Restored {name} {new_ver} -> {old_ver} (prevented cooldown downgrade)')
            restored.append((name, new_ver, old_ver))
    return restored


def main() -> int:
    workdir = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd()
    restore_downgrades(workdir)
    return 0


if __name__ == '__main__':
    sys.exit(main())
