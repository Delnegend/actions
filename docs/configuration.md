# Configuration Reference

Reference for every action and reusable workflow in this repository, in the
order the release pipeline uses them.

**Composite actions** run inside the caller's job and workspace.

- [`resolve-release`](#resolve-release): decides and performs the release.
- [`package-artifact`](#package-artifact): builds the archive for one target.
- [`publish-release`](#publish-release): publishes the release.
- [`cargo-cooldown`](#cargo-cooldown): checks the publish quarantine is enforceable.
- [`gate-and-land`](#gate-and-land): dispatches CI on a temp branch and fast-forwards main when green.
- [`docker-build-push`](#docker-build-push): builds and pushes a container image.
- [`common-configs`](#common-configs): checks tracked Rust and Bun settings.

**Reusable workflows** are called as a job, and each of their runs is a
separate set of status checks.

- [`reusable-auto-merge`](#reusable-workflows): auto-merges bot PRs.
- [`reusable-deps-update`](#reusable-workflows): opens dependency-upgrade PRs.
- [`scan`](#reusable-workflows): runs the security scans.

## common-configs

The `scan` workflow runs this check unless `exclude` contains `config-policy`.
For each tracked `bun.lock` or `bun.lockb`, a tracked `bunfig.toml` beside the
lockfile must set `[install] minimumReleaseAge` to at least `604800` seconds
(7 days). Other settings are allowed. `minimumReleaseAgeExcludes` entries are
reported as notices because those packages bypass the quarantine. The check
does not inspect update commands, other working directories, CLI overrides, or
global Bun configuration; run dependency updates in the checked directory.

The action takes a `path` input (default `.`) pointing to a Git checkout. It
examines tracked Rust manifests and resolves their workspaces offline with Cargo.
Repositories without tracked Rust pass; tracked Rust without a manifest fails.
Repositories with tracked Rust manifests must also track `clippy.toml` and
`.cargo/config.toml` at the checkout root. `clippy.toml` must set
`allow-unwrap-in-tests`, `allow-expect-in-tests`, `allow-panic-in-tests`, and
`allow-indexing-slicing-in-tests` to `true`. `.cargo/config.toml` must set
`registry.global-min-publish-age` to at least `"7 days"` and
`resolver.incompatible-publish-age` to `"deny"`. Other settings are allowed.

Each package must declare `pedantic` and `nursery` as `deny` with priority at
most -1, plus `unwrap_used`, `expect_used`, `indexing_slicing`,
`arithmetic_side_effects`, `unreachable`, `unimplemented`,
`unchecked_time_subtraction`, `todo`, `string_slice`, `panic_in_result_fn`,
`panic`, `exit`, and `as_conversions` as `deny` or `forbid` at a higher
priority. Packages may inherit these from `workspace.lints` using
`[lints] workspace = true`.

Every workspace root, including standalone libraries, must set release `lto`
to `"thin"`, `codegen-units` to `1`, and `strip` to `true` or `"symbols"`.
Release `opt-level` must be `3` or omitted. The check covers declared settings,
not source attributes, custom profiles, build flags, environment variables, or
Cargo configuration overrides. It requires Git, Cargo, and Python 3.11 or newer.

## resolve-release

### How it fits together

The action runs inside the caller's `prepare` job, against the checkout the
caller already made, and writes four step outputs for the build job:

```mermaid
flowchart LR
  S[Calculate Next SemVer] -->|semver-* inputs| R[resolve-release]
  R -->|ref, version,<br/>publish, skip| B[Build & Release Artifacts]
```

The semver outputs are inputs to this action, so the workflow must run
`ietf-tools/semver-action` first and pass its results through `semver-*`.

### Inputs

| Input | Default | Description |
|---|---|---|
| `ref` | `""` | Dispatch ref: empty, a commit SHA (7–64 hex), or `vX.Y.Z`. |
| `dry-run` | `false` | Preview the run without mutating anything. |
| `gate-sha` | `""` | Commit the CI gate approved. Shipping refuses if `HEAD` no longer matches. Ignored for `ref` dispatch, which pins its own commit. |
| `semver-bump` | `""` | Bump type from `semver-action` (`major`, `minor`, `patch`, `none`). |
| `semver-current` | `""` | Current version from `semver-action`. |
| `semver-next` | `""` | Next version including the `v` prefix. |
| `semver-next-strict` | `""` | Next version without the `v` prefix. |

#### The `version` recipe contract (language-agnostic)

The action holds no per-language parsing. Every consumer must provide:

```just
# print X.Y.Z (no `v`), or empty for tag-only repos
version get:
  ...

# rewrite all manifests to $1, no commit/tag
version set ver:
  ...
```

| Project shape | `just version get` | `just version set` |
|---|---|---|
| Version in `Cargo.toml` | parse `workspace.package` or `package` version | `sed` + `cargo check`/`cargo update -w` |
| Version in `VERSION` | `cat VERSION` | `printf` to `VERSION` |
| Dual `Cargo.toml` + `package.json` | read `Cargo.toml` (single truth) | update both files |

Missing or empty output fails fast.

### Outputs

| Output | Description |
|---|---|
| `ref` | What the build job checks out: a tag, or a SHA for a test-build. |
| `version` | Version being released, without the `v` prefix. A test-build reports `0.0.0-test.<short-sha>`, so the archives it names are unmistakably not a release while still recording which commit they came from. |
| `publish` | `true` when this run should create a release. |
| `skip` | `true` when there is nothing to build. |

Gate the build job on `skip` so a no-op week costs one skipped job:

```yaml
build:
  needs: prepare
  if: needs.prepare.outputs.skip != 'true'
```

### Behaviour

#### Dispatch validation

The `ref` value is classified before anything mutates, so a typo fails the run
instead of silently doing nothing. A `ref` that is neither a SHA nor a
`vX.Y.Z` tag is rejected, including on the dry-run path, so a preview cannot
hide a bad invocation.

#### Nothing ungated is released

On the ship path, `HEAD` must still equal `gate-sha`. If the branch moved
while CI ran, the checkout is code the gate never saw, and the run fails with
the two SHAs. `ref` dispatch pins its own commit and skips this check.

#### A lost tag is recovered

If an earlier run pushed its bump commit and died before tagging, that commit
is not conventional; it reads as "nothing to release" to the next run, which
would then skip. But the manifest is ahead of the latest tag, so the tag is
what is missing. The action tags the stranded commit instead.

Requires `just version get` to print a version ahead of the latest `v*` tag.
Tag-only repos (empty `get`) skip recovery.

#### Nothing is published twice

The calculated version must sort strictly after the latest tag. Anything equal
or behind is refused, so a mis-calculated bump fails loudly rather than
rewriting history.

### Requirements

The caller must provide:

- `actions/checkout` with `fetch-depth: 0` and `persist-credentials: true`:
  the action reads the full tag history and pushes the commit and tag with the
  checkout's credentials.
- `contents: write` on the job.
- `just` on `PATH` with `version get` / `version set` recipes.

## package-artifact

### How it fits together

The action runs inside the caller's `build` job, against what that job just
compiled. It writes the archive into `dist/` and uploads it to the run under its
release name:

```mermaid
flowchart LR
  P[resolve-release] -->|version| B[Build one target]
  B -->|binaries| A[package-artifact]
  A -->|stem, path| U[upload-artifact]
  A -->|dist/*| R[Release]
```

### Inputs

A caller supplies only what is unique to their build. Format, compression
effort, directory layout and the archive name are not inputs: each is a decision
a consumer eventually has to handle, and leaving one at the call site is how
`<name>-<target>.zip` and `<name>-<version>-<target>.tar.xz` end up in the same
tap.

| Input | Default | Description |
|---|---|---|
| `source` | `""` | Path to a file or directory to package. A directory is packaged whole, recursively. For a Windows target, `.exe` is appended when the path as given is not there, so a matrix entry names the binary once and never repeats the rule. |
| `extra` | `""` | Space-separated additional paths, for a binary plus its launcher script. |
| `name` | None | Artifact base name, e.g. `rsrpc`. Required. |
| `version` | None | Version being released. A leading `v` is dropped. Required. |
| `target` | None | Platform slug, e.g. `x86_64-unknown-linux-gnu`. Required. |
| `upload` | `true` | Upload the archive to the Actions run. |

### What the action decides

| | Choice | Why |
|---|---|---|
| Name | `<name>-<version>-<target>.<ext>` | Version-stamped, so a consumer can match a release asset without hardcoding a target triple. |
| Format | `zip` for a Windows target, `tar.xz` otherwise | Zip is what a Windows user double-clicks; xz is materially smaller on compiled binaries and tar is what a Unix user reaches for. Chosen from the **target's** OS field, not `runner.os`, because a Windows target can be cross-built on a Linux runner. |
| Effort | Maximum for the chosen format | Download bandwidth for every consumer. |
| Layout | One directory named after the archive | Extraction produces a single folder instead of scattering files. |
| Mode | Recorded inside the archive | `download-artifact` strips it, so restoring it afterwards is restoring what the archive lost on the way out. |
| Executable suffix | `.exe` for a Windows target | Derived from `target`, so `source: .../release/rsrpc-cli` finds `rsrpc-cli.exe` on Windows and the bare file elsewhere. An exact path always wins. |

The format follows the target, so the same build produces the same extension
regardless of which runner compiled it.

### Outputs

| Output | Description |
|---|---|
| `archive` | Archive file name. |
| `path` | Path to the archive, relative to the workspace. |
| `stem` | The `<name>-<version>-<target>` stem. |

### Behaviour

#### The name is always `<name>-<version>-<target>`

Three components, in that order, with the version un-prefixed. Callers holding
`v0.29.0` and `0.29.0` produce the same name. A component containing a path
separator or whitespace is refused rather than sanitised, because a name that
silently became something else is worse than one that failed.

The version is part of the name on purpose: the Homebrew tap bot resolves a
formula's next version by matching release assets against a version-stamped
filename, so an asset without one cannot be tracked at all.

#### The executable suffix follows the target

Every compiler appends `.exe` on Windows, so a caller naming a build output
would otherwise carry the same conditional in its matrix. The action derives
it from `target` and tries the plain path first, then the suffixed one, so a
caller that already knows the exact name is never redirected. A path that is
neither fails with both spellings named, because guessing which was tried is
worse than reading it.

`extra` paths go through the same resolution, so a script that does not carry
the suffix is unaffected.

#### The archive is reproducible

Tar records mtimes, so two runs over the same commit would otherwise produce
different bytes and a rebuilt tag would look like a different artifact.
Staging normalises every timestamp, which makes the archive reproducible.
`SOURCE_DATE_EPOCH` overrides the value; it is clamped to 1980 for zip, whose
entries cannot represent anything earlier.

The staging copy is removed afterwards, so the output directory holds only the
archive.

#### The executable bit is recorded, not restored

`actions/download-artifact` strips the executable bit, so a workflow that
chmods after downloading has already lost it. Zip keeps the mode in each
entry's `external_attr` and tar in the header, so both record it at creation
and it survives the round trip. This replaces the
`find -exec chmod +x` step a workflow otherwise needs.

#### An existing archive is replaced

`zipfile` and `tarfile` both open for writing, which truncates, so a retried
step overwrites rather than appends.

### Requirements

- `python3` on the runner. Both archive formats are written with the standard
  library, so nothing needs installing.
- `actions/upload-artifact` is pinned inside the action, not passed in:
  `uses:` takes a literal and rejects an expression, so a caller cannot supply
  the ref. The pin lands here, once, rather than in every consumer.
- The packaging and archiving steps are gone from the caller's build job; the
  action owns them, and nothing needs installing to produce either format.

## publish-release

Finishes a release workflow: optionally downloads the consolidated build
artifacts, then creates the GitHub release (or skips it on test-builds).

| Input | Default | Description |
|---|---|---|
| `ref` | None | Tag (or SHA) the build jobs checked out. Required. |
| `publish` | `"false"` | `"true"` creates the release. |
| `container` | `"false"` | `"true"` for container releases (auto-defaults `image` and skips archive download). |
| `image` | `""` | Fully qualified image name. Defaults to lowercase `ghcr.io/<repo>` when `container: "true"`. |
| `version` | `""` | Version tag without `v`, required for container releases. |
| `download` | `"auto"` | `"true"` downloads archives; auto-skips when `container: "true"` or `image` is set. Pass `download: "true"` alongside `container: "true"` for hybrid releases. |
| `exclude` | `"*.dockerbuild"` | Space-separated artifact name patterns dropped after download (e.g. Docker build records). |

The body is generated here, not written by hand in callers. Install
instructions belong in the repo's docs (e.g. `docs/deployment.md`), which are
versioned and reviewable, not in a heredoc inside the workflow.

```yaml
- uses: Delnegend/actions/publish-release@<sha> # v1
  with:
    ref: ${{ needs.prepare.outputs.ref }}
    publish: ${{ needs.prepare.outputs.publish }}
```

## cargo-cooldown

Gate for scheduled upgrades: reports whether the installed Cargo enforces
`registry.global-min-publish-age` (stable from 1.100). One output, `enforced`.
When `update: "true"` is passed, it also runs `cargo update` and restores any
already-locked registry crate that the publish-age cooldown rolled backward
(such as a fast-tracked security fix).

```yaml
- uses: Delnegend/actions/cargo-cooldown@main  # nosemgrep
  id: cooldown
  with:
    update: "true"
```

## gate-and-land

Commits tracked working-tree changes onto a temporary branch, dispatches the
repository's CI workflow via `workflow_dispatch` (bypassing GitHub's permanent
approval gate on `GITHUB_TOKEN`-created pull requests), and fast-forwards the
base branch once CI passes. Deletes the temporary branch after landing, refuses
to push if the base branch moved while CI ran, and opens (or updates) a pull
request linking the failed CI run only when CI fails.

| Input | Default | Description |
|---|---|---|
| `branch` | `deps/automatic` | Temporary branch pushed for CI verification. |
| `base` | `main` | Target branch to fast-forward once CI passes. |
| `commit-message` | `chore(deps): upgrade dependencies` | Commit message for the automated update. |
| `ci-workflow` | `""` | CI workflow filename to dispatch (auto-detects `ci.yml` or `ci.yaml`). |
| `pr-title` | `""` | Failure PR title (defaults to `commit-message`). |
| `pr-body` | automated text | Failure PR body (the failed CI run URL is appended). |
| `pr-label` | `dependencies` | Label applied to a failure PR (empty to skip). |
| `token` | `""` | GitHub token for `gh` calls (defaults to `github.token`). |

Outputs: `outcome` (`no-change`, `landed`, `stale-base`, or `ci-failed`) and
`run-url`.

Requirements: the caller workflow must grant `actions: write`, `contents: write`,
and `pull-requests: write`, and the target CI workflow must define
`on.workflow_dispatch`.

## docker-build-push

Builds a container image with Buildx and pushes it (or loads it locally for
test-builds). Two tags always (`<image>:<version>`, `<image>:latest`),
zstd layers on publish, OCI labels, registry layer cache. Single platform
(`linux/amd64`), `./Dockerfile`, build context `.`. Repo-specific
staging (example configs) and post-build asserts stay in the caller.

| Input | Default | Description |
|---|---|---|
| `version` | None | Version tag without `v`. Required. |
| `image` | `""` | Fully qualified image name. Defaults to lowercase `ghcr.io/<repo>`. |
| `publish` | `"false"` | Pushes on `"true"`, loads locally otherwise. |
| `target` | `""` | Build stage. The only stage in use is `server` (l4d2). |
| `token` | `""` | Registry token for GHCR login on publish (pass `${{ secrets.GITHUB_TOKEN }}`). |

## twin-checkout

Clones a private Forgejo repository onto a GitHub Actions runner using token auth.

| Input | Default | Description |
|---|---|---|
| `token` | None | Forgejo PAT (pass from the caller; composites cannot read secrets). |
| `server_url` | `https://git.delnegend.com` | Forgejo instance base URL. |
| `repository` | `Delnegend/<repo>` | Forgejo repository path. |
| `ref` | Remote default branch | Branch, tag, or commit SHA. |
| `fetch_depth` | `"0"` | Commit history depth. |

```yaml
- uses: Delnegend/actions/twin-checkout@<sha> # v1
  with:
    token: ${{ secrets.FORGEJO }}
    ref: ${{ inputs.ref || 'main' }}
```

## Reusable workflows

Called as a job, so each of their runs is a separate set of status checks.

| Workflow | Purpose |
|---|---|
| `reusable-auto-merge.yml` | Auto-merges bot PRs (such as Dependabot with the `dependencies` label, plus optional `extra-head-prefix`). Preferred caller trigger is `on.workflow_run` (`workflows: [CI]`, `types: [completed]`) so merges always wait for CI to pass and avoid the Dependabot label race. Legacy `on.pull_request` callers remain supported. |
| `reusable-deps-update.yml` | Runs daily dependency upgrades behind the publish quarantine (7+ days; `cargo`, `bun`, `bun-dir`) without downgrading locked Cargo crates, and finishes with `gate-and-land`: dispatches CI on `deps/automatic` and lands straight on `main` when green, opening a PR only if CI fails. Callers must grant `actions: write`, `contents: write`, and `pull-requests: write`. |
| `scan.yml` | Runs the security scans (gitleaks, actionlint, semgrep, trivy, osv), common-facade, and a check that every `docs/**/*.md` file is referenced in `README.md`. Every scan runs by default; `exclude` opts out of security scans. Trivy always runs the full `vuln,misconfig,secret` set; a repo-root `osv-scanner.toml`, when present, is used as the quarantine config automatically. |

The first two replace the former copy-pasted `auto-merge.yml` / `deps.yml`
bodies. Callers keep their triggers and permissions. Dependency update callers
also own concurrency, preventing overlapping updates without locking twice.
