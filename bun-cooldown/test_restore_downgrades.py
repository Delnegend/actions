import datetime
import http.server
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

SCRIPT = Path(__file__).with_name('restore-downgrades.py').resolve()
spec = importlib.util.spec_from_file_location('bun_restore_downgrades', SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def make_lock(packages, *, trailing_commas=True):
    lines = ['{', '  "lockfileVersion": 2,', '  "packages": {']
    items = list(packages.items())
    for idx, (key, entry) in enumerate(items):
        comma = ',' if (trailing_commas or idx < len(items) - 1) else ''
        lines.append(f'    {json.dumps(key)}: {json.dumps(entry)}{comma}')
    lines.append('  }' + (',' if trailing_commas else ''))
    lines.append('}')
    return '\n'.join(lines) + '\n'


def reg(name, version, url='', integrity='sha512-abc=='):
    return [f'{name}@{version}', url, {}, integrity]


def init_git(root: Path):
    subprocess.run(['git', '-C', str(root), 'init', '-q'], check=True)
    subprocess.run(['git', '-C', str(root), 'config', 'user.email', 'ci@example.com'], check=True)
    subprocess.run(['git', '-C', str(root), 'config', 'user.name', 'CI'], check=True)


class BunRestoreDowngradesTests(unittest.TestCase):
    def test_strip_jsonc_handles_comments_trailing_commas_and_urls(self):
        raw = """
        {
          // line comment
          "packages": {
            "foo": ["foo@1.2.3", "https://registry.npmjs.org/foo/-/foo-1.2.3.tgz", {"note": "a, } // not comment"}, "sha512-x",],
            /* block
               comment */
          },
        }
        """
        parsed = json.loads(mod.strip_jsonc(raw))
        self.assertEqual(parsed['packages']['foo'][1], 'https://registry.npmjs.org/foo/-/foo-1.2.3.tgz')
        self.assertEqual(parsed['packages']['foo'][2]['note'], 'a, } // not comment')

    def test_finds_only_registry_downgrades_in_same_compat_track(self):
        old_lock = make_lock({
            '@scope/pkg': reg('@scope/pkg', '2.5.9'),
            'parent/@scope/pkg': reg('@scope/pkg', '2.5.1'),
            'upgraded': reg('upgraded', '1.2.3'),
            'zero-minor': reg('zero-minor', '0.2.4'),
            'cross-major': reg('cross-major', '2.0.0'),
            'pre-pkg': reg('pre-pkg', '1.0.0'),
            'local-ws': ['local-ws@workspace:packages/ws', {}],
            'git-dep': ['git-dep@github:org/repo#abc123', '', {}, ''],
            'nested/child': reg('child', '3.1.4'),
        })
        new_lock = make_lock({
            '@scope/pkg': reg('@scope/pkg', '2.5.8'),
            'parent/@scope/pkg': reg('@scope/pkg', '2.5.1'),
            'upgraded': reg('upgraded', '1.2.5'),
            'zero-minor': reg('zero-minor', '0.1.9'),
            'cross-major': reg('cross-major', '1.9.9'),
            'pre-pkg': reg('pre-pkg', '1.0.0-rc.1'),
            'local-ws': ['local-ws@workspace:packages/ws', {}],
            'git-dep': ['git-dep@github:org/repo#def456', '', {}, ''],
            'nested/child': reg('child', '3.1.2'),
        })
        self.assertEqual(
            mod.find_downgrades(old_lock, new_lock),
            [
                ('@scope/pkg', '2.5.8', '2.5.9'),
                ('child', '3.1.2', '3.1.4'),
                ('pre-pkg', '1.0.0-rc.1', '1.0.0'),
            ],
        )

    def test_restores_downgrade_in_subdir_merging_parent_bunfig_and_preserving_other_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_git(root)

            # Repo-root bunfig.toml and sibling Cargo.lock (simulating dual Rust+Bun repo).
            (root / 'bunfig.toml').write_text(
                '[install]\nminimumReleaseAge = 604800\nminimumReleaseAgeExcludes = ["@types/node"]\n'
            )
            (root / 'Cargo.lock').write_text('original cargo lock\n')

            frontend = root / 'frontend'
            frontend.mkdir()
            (frontend / 'package.json').write_text('{"name":"web","dependencies":{"foo":"^1.2.0"}}\n')
            old_lock = make_lock({
                'foo': reg('foo', '1.2.4'),
                'bar': reg('bar', '2.0.0'),
            })
            (frontend / 'bun.lock').write_text(old_lock)
            subprocess.run(['git', '-C', tmp, 'add', '.'], check=True)
            subprocess.run(['git', '-C', tmp, 'commit', '-q', '-m', 'init'], check=True)

            # Simulate cargo-cooldown already editing Cargo.lock, and bun update downgrading foo while upgrading bar.
            (root / 'Cargo.lock').write_text('updated cargo lock\n')
            (frontend / 'package.json').write_text('{"name":"web","dependencies":{"foo":"^1.2.3"}}\n')
            (frontend / 'bun.lock').write_text(make_lock({
                'foo': reg('foo', '1.2.3'),
                'bar': reg('bar', '2.0.1'),
            }))

            calls = []

            def fake_runner(cmd, cwd, check):
                # package.json and bun.lock must have been reset to HEAD before retry.
                self.assertEqual(
                    (frontend / 'package.json').read_text(),
                    '{"name":"web","dependencies":{"foo":"^1.2.0"}}\n',
                )
                # Cargo.lock outside frontend must remain untouched.
                self.assertEqual((root / 'Cargo.lock').read_text(), 'updated cargo lock\n')
                calls.append((cmd, cwd))
                (frontend / 'package.json').write_text('{"name":"web","dependencies":{"foo":"^1.2.4"}}\n')
                (frontend / 'bun.lock').write_text(make_lock({
                    'foo': reg('foo', '1.2.4'),
                    'bar': reg('bar', '2.0.1'),
                }))

            restored = mod.restore_downgrades(frontend, runner=fake_runner)
            self.assertEqual(len(calls), 1)
            self.assertEqual(
                calls[0][0],
                ['bun', 'update', '--minimum-release-age-excludes=@types/node,foo@1.2.4'],
            )
            self.assertEqual(Path(calls[0][1]), frontend.resolve())
            self.assertEqual(restored, [('foo', '1.2.3', '1.2.4')])
            self.assertEqual((root / 'Cargo.lock').read_text(), 'updated cargo lock\n')

    def test_noop_when_only_upgrades_occur(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_git(root)
            (root / 'bun.lock').write_text(make_lock({'bar': reg('bar', '2.0.0')}))
            subprocess.run(['git', '-C', tmp, 'add', 'bun.lock'], check=True)
            subprocess.run(['git', '-C', tmp, 'commit', '-q', '-m', 'init'], check=True)
            (root / 'bun.lock').write_text(make_lock({'bar': reg('bar', '2.0.1')}))

            called = False

            def fake_runner(*args, **kwargs):
                nonlocal called
                called = True

            self.assertEqual(mod.restore_downgrades(root, runner=fake_runner), [])
            self.assertFalse(called)

    def test_unrestorable_downgrade_stops_cleanly_without_false_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_git(root)
            (root / 'package.json').write_text('{"name":"web"}\n')
            (root / 'bun.lock').write_text(make_lock({'child': reg('child', '1.0.1')}))
            subprocess.run(['git', '-C', tmp, 'add', '.'], check=True)
            subprocess.run(['git', '-C', tmp, 'commit', '-q', '-m', 'init'], check=True)

            downgraded = make_lock({'child': reg('child', '1.0.0')})
            (root / 'bun.lock').write_text(downgraded)

            calls = []

            def fake_runner(cmd, cwd, check):
                calls.append(cmd)
                # Parent constraint keeps child pinned at 1.0.0 despite exclusion.
                (root / 'bun.lock').write_text(downgraded)

            restored = mod.restore_downgrades(root, runner=fake_runner)
            self.assertEqual(len(calls), 1)
            self.assertEqual(restored, [])

    @unittest.skipUnless(shutil.which('bun'), 'bun not installed')
    def test_end_to_end_with_real_bun_and_local_registry(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        old_ts = (now - datetime.timedelta(days=30)).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        ok_ts = (now - datetime.timedelta(days=10)).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        fast_ts = (now - datetime.timedelta(hours=12)).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        too_new_ts = (now - datetime.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%S.000Z')

        def pkg_doc(name, port, specs):
            return {
                'name': name,
                'dist-tags': {'latest': specs[-1][0]},
                'time': {v: ts for v, ts in specs},
                'versions': {
                    v: {
                        'name': name,
                        'version': v,
                        'dist': {'tarball': f'http://127.0.0.1:{port}/{name}-{v}.tgz'},
                    }
                    for v, _ in specs
                },
            }

        state = {'steady_101': False}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                port = self.server.server_port
                steady_specs = [('1.0.0', old_ts)]
                if state['steady_101']:
                    steady_specs += [('1.0.1', ok_ts), ('1.0.2', too_new_ts)]
                docs = {
                    '/fastpkg': pkg_doc('fastpkg', port, [
                        ('1.2.3', old_ts),
                        ('1.2.4', fast_ts),
                        ('1.2.5', too_new_ts),
                    ]),
                    '/steady': pkg_doc('steady', port, steady_specs),
                    '/exempted': pkg_doc('exempted', port, [
                        ('2.0.0', old_ts),
                        ('2.0.1', too_new_ts),
                    ]),
                }
                doc = docs.get(self.path)
                if not doc:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(doc).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        port = srv.server_port
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                init_git(root)
                cache_dir = root / '.bun-cache'
                tmp_dir = root / '.bun-tmp'
                cache_dir.mkdir()
                tmp_dir.mkdir()
                env = os.environ.copy()
                env['BUN_TMPDIR'] = str(tmp_dir)
                env['BUN_INSTALL_CACHE_DIR'] = str(cache_dir)

                (root / '.gitignore').write_text('.bun-cache/\n.bun-tmp/\n')
                (root / 'package.json').write_text(json.dumps({
                    'name': 'app',
                    'dependencies': {
                        'fastpkg': '^1.2.0',
                        'steady': '^1.0.0',
                        'exempted': '^2.0.0',
                    },
                }) + '\n')
                (root / 'bunfig.toml').write_text(
                    f'[install]\nregistry = "http://127.0.0.1:{port}"\n'
                    'minimumReleaseAge = 604800\n'
                    'minimumReleaseAgeExcludes = ["exempted"]\n'
                )

                # Seed lockfile with fast-tracked fastpkg@1.2.4 (12h old), steady@1.0.0, exempted@2.0.1.
                subprocess.run(
                    ['bun', 'install', '--lockfile-only', '--no-cache', '--minimum-release-age-excludes=exempted,fastpkg@1.2.4'],
                    cwd=tmp,
                    check=True,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                subprocess.run(['git', '-C', tmp, 'add', '.gitignore', 'package.json', 'bunfig.toml', 'bun.lock'], check=True)
                subprocess.run(['git', '-C', tmp, 'commit', '-q', '-m', 'seed fast-tracked lockfile'], check=True)

                # New 10d-old steady@1.0.1 (and 1h-old steady@1.0.2) appear; plain bun update downgrades fastpkg -> 1.2.3.
                state['steady_101'] = True
                subprocess.run(
                    ['bun', 'update', '--lockfile-only', '--no-cache'],
                    cwd=tmp,
                    check=True,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                downgraded_entries = mod.registry_entries((root / 'bun.lock').read_text())
                self.assertEqual(downgraded_entries['fastpkg'], ('fastpkg', '1.2.3'))
                self.assertEqual(downgraded_entries['steady'], ('steady', '1.0.1'))

                def bun_lockfile_runner(cmd, cwd, check):
                    subprocess.run(
                        [*cmd, '--lockfile-only', '--no-cache'],
                        cwd=cwd,
                        check=check,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )

                restored = mod.restore_downgrades(root, runner=bun_lockfile_runner)
                self.assertEqual(restored, [('fastpkg', '1.2.3', '1.2.4')])

                final_entries = mod.registry_entries((root / 'bun.lock').read_text())
                # fastpkg restored to 1.2.4 (NOT unquarantined 1.2.5)
                self.assertEqual(final_entries['fastpkg'], ('fastpkg', '1.2.4'))
                # steady still upgraded to 10d-old 1.0.1 (NOT 1h-old 1.0.2)
                self.assertEqual(final_entries['steady'], ('steady', '1.0.1'))
                # exempted kept its bunfig.toml exclusion (2.0.1)
                self.assertEqual(final_entries['exempted'], ('exempted', '2.0.1'))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
