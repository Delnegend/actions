import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name('restore-downgrades.py').resolve()
spec = importlib.util.spec_from_file_location('restore_downgrades', SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

REGISTRY = 'registry+https://github.com/rust-lang/crates.io-index'


def make_lock(entries):
    blocks = []
    for name, version, source in entries:
        lines = ['[[package]]', f'name = "{name}"', f'version = "{version}"']
        if source:
            lines.append(f'source = "{source}"')
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks) + '\n'


class RestoreDowngradesTests(unittest.TestCase):
    def test_finds_only_registry_downgrades_in_same_compat_track(self):
        old_lock = make_lock([
            ('url', '2.5.9', REGISTRY),
            ('form_urlencoded', '1.2.3', REGISTRY),
            ('jiff', '0.2.42', REGISTRY),
            ('windows-sys', '0.52.0', REGISTRY),
            ('windows-sys', '0.61.2', REGISTRY),
            ('local-pkg', '1.2.0', None),
            ('pre-pkg', '1.0.0', REGISTRY),
        ])
        new_lock = make_lock([
            ('url', '2.5.8', REGISTRY),
            ('form_urlencoded', '1.2.2', REGISTRY),
            ('jiff', '0.2.45', REGISTRY),
            ('windows-sys', '0.52.0', REGISTRY),
            ('windows-sys', '0.61.2', REGISTRY),
            ('local-pkg', '1.1.0', None),
            ('pre-pkg', '1.0.0-rc.1', REGISTRY),
        ])
        self.assertEqual(
            mod.find_downgrades(old_lock, new_lock),
            [
                ('form_urlencoded', '1.2.2', '1.2.3'),
                ('pre-pkg', '1.0.0-rc.1', '1.0.0'),
                ('url', '2.5.8', '2.5.9'),
            ],
        )

    def test_restores_downgrade_and_skips_transitively_restored_crate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(['git', '-C', tmp, 'init', '-q'], check=True)
            subprocess.run(['git', '-C', tmp, 'config', 'user.email', 'ci@example.com'], check=True)
            subprocess.run(['git', '-C', tmp, 'config', 'user.name', 'CI'], check=True)

            old_lock = make_lock([
                ('form_urlencoded', '1.2.3', REGISTRY),
                ('url', '2.5.9', REGISTRY),
                ('jiff', '0.2.42', REGISTRY),
            ])
            (root / 'Cargo.lock').write_text(old_lock)
            subprocess.run(['git', '-C', tmp, 'add', 'Cargo.lock'], check=True)
            subprocess.run(['git', '-C', tmp, 'commit', '-q', '-m', 'init'], check=True)

            downgraded_lock = make_lock([
                ('form_urlencoded', '1.2.2', REGISTRY),
                ('url', '2.5.8', REGISTRY),
                ('jiff', '0.2.45', REGISTRY),
            ])
            (root / 'Cargo.lock').write_text(downgraded_lock)

            calls = []

            def fake_runner(cmd, cwd, check, env):
                calls.append((cmd, env.get('CARGO_RESOLVER_INCOMPATIBLE_PUBLISH_AGE')))
                # Simulate restoring form_urlencoded also restoring url (or vice versa).
                (root / 'Cargo.lock').write_text(make_lock([
                    ('form_urlencoded', '1.2.3', REGISTRY),
                    ('url', '2.5.9', REGISTRY),
                    ('jiff', '0.2.45', REGISTRY),
                ]))

            restored = mod.restore_downgrades(root, runner=fake_runner)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], ['cargo', 'update', '-p', 'form_urlencoded@1.2.2', '--precise', '1.2.3'])
            self.assertEqual(calls[0][1], 'allow')
            self.assertEqual(restored, [('form_urlencoded', '1.2.2', '1.2.3')])

    def test_noop_when_only_upgrades_occur(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(['git', '-C', tmp, 'init', '-q'], check=True)
            subprocess.run(['git', '-C', tmp, 'config', 'user.email', 'ci@example.com'], check=True)
            subprocess.run(['git', '-C', tmp, 'config', 'user.name', 'CI'], check=True)
            (root / 'Cargo.lock').write_text(make_lock([('jiff', '0.2.42', REGISTRY)]))
            subprocess.run(['git', '-C', tmp, 'add', 'Cargo.lock'], check=True)
            subprocess.run(['git', '-C', tmp, 'commit', '-q', '-m', 'init'], check=True)
            (root / 'Cargo.lock').write_text(make_lock([('jiff', '0.2.45', REGISTRY)]))

            called = False

            def fake_runner(*args, **kwargs):
                nonlocal called
                called = True

            self.assertEqual(mod.restore_downgrades(root, runner=fake_runner), [])
            self.assertFalse(called)


if __name__ == '__main__':
    unittest.main()
