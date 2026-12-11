import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name('update-skipping-stuck.py').resolve()
spec = importlib.util.spec_from_file_location('update_skipping_stuck', SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

REGISTRY = 'registry+https://github.com/rust-lang/crates.io-index'

STUCK_ERROR = """error: failed to select a version for the requirement `serde = "^1.0.229"`
  version 1.0.229 is yanked
  version 1.0.230 is too new (published 3 days ago, minimum age 7 days)
location searched: crates.io index
required by package `axum-auth-gate v0.1.1`
    ... which satisfies dependency `axum-auth-gate = "^0.1.1"` of package `zero-g v1.13.0 (/work/zero-g)`
"""


def make_lock(entries):
    blocks = []
    for name, version, source in entries:
        lines = ['[[package]]', f'name = "{name}"', f'version = "{version}"']
        if source:
            lines.append(f'source = "{source}"')
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks) + '\n'


class Result:
    def __init__(self, returncode, stderr=''):
        self.returncode = returncode
        self.stderr = stderr


class UpdateSkippingStuckTests(unittest.TestCase):
    def test_reads_stuck_crates_from_cargo_error(self):
        self.assertEqual(mod.stuck_crates(STUCK_ERROR), ['serde', 'axum-auth-gate'])
        self.assertEqual(mod.stuck_crates('error: something else'), [])

    def test_lists_registry_packages_with_versions_and_skips_path_crates(self):
        lock = make_lock([
            ('serde', '1.0.230', REGISTRY),
            ('allocator-api2', '0.2.22', REGISTRY),
            ('allocator-api2', '0.4.0', REGISTRY),
            ('zero-g', '1.13.0', None),
        ])
        self.assertEqual(
            mod.registry_packages(lock),
            [('allocator-api2', '0.2.22'), ('allocator-api2', '0.4.0'), ('serde', '1.0.230')],
        )

    def test_retries_without_the_stuck_crate_until_cargo_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Cargo.lock').write_text(make_lock([
                ('serde', '1.0.230', REGISTRY),
                ('url', '2.5.9', REGISTRY),
            ]))
            calls = []

            def fake_runner(cmd, **kwargs):
                calls.append(cmd)
                return Result(101, STUCK_ERROR) if '-p' in cmd and 'serde@1.0.230' in cmd else Result(0)

            ok, skipped = mod.update_skipping_stuck(root, runner=fake_runner)
            self.assertTrue(ok)
            self.assertEqual(skipped, ['serde'])
            self.assertEqual(calls[0], ['cargo', 'update', '-p', 'serde@1.0.230', '-p', 'url@2.5.9'])
            self.assertEqual(calls[1], ['cargo', 'update', '-p', 'url@2.5.9'])

    def test_fails_when_cargo_error_is_not_a_stuck_crate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Cargo.lock').write_text(make_lock([('url', '2.5.9', REGISTRY)]))
            ok, skipped = mod.update_skipping_stuck(
                root, runner=lambda cmd, **kw: Result(101, 'error: network unreachable')
            )
            self.assertFalse(ok)
            self.assertEqual(skipped, [])

    def test_fails_instead_of_looping_when_the_same_crate_is_reported_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Cargo.lock').write_text(make_lock([
                ('serde', '1.0.230', REGISTRY),
                ('url', '2.5.9', REGISTRY),
            ]))
            only_serde = STUCK_ERROR.split('required by')[0]
            ok, skipped = mod.update_skipping_stuck(
                root, runner=lambda cmd, **kw: Result(101, only_serde)
            )
            self.assertFalse(ok)
            self.assertEqual(skipped, ['serde'])


if __name__ == '__main__':
    unittest.main()
