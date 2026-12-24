# Configuration Reference

Reference for every action and reusable workflow in this repository, in the
order the release pipeline uses them.

**Composite actions** run inside the caller's job and workspace.

- [`resolve-release`](#resolve-release): decides and performs the release.
- [`package-artifact`](#package-artifact): builds the archive for one target.
- [`publish-release`](#publish-release): publishes the release.
- [`cargo-cooldown`](#cargo-cooldown): checks the publish quarantine is enforceable.
- [`bun-cooldown`](#bun-cooldown): checks the Bun publish quarantine is enforceable and preserves fast-tracked packages.
- [`gate-and-land`](#gate-and-land): dispatches CI on a temp branch and fast-forwards main when green.
- [`docker-build-push`](#docker-build-push): builds and pushes a container image.

**Reusable workflows** are called as a job, and each of their runs is a
separate set of status checks.

- [`reusable-auto-merge`](#reusable-workflows): auto-merges bot PRs.
- [`reusable-deps-update`](#reusable-workflows): opens dependency-upgrade PRs.
- [`reusable-release-prepare`](#reusable-workflows): runs release semver calculation and tagging.
- [`reusable-rust-build`](#reusable-workflows): builds and packages Linux-hosted Rust release binaries.
- [`reusable-rust-ci`](#reusable-workflows): runs a Rust project's `just check`.
- [`reusable-rust-windows-msi`](#reusable-workflows): builds Windows Rust binaries and WiX v5 MSI installers.
- [`scan`](#reusable-workflows): runs security scans and `Delnegend/stencil`.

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

If `cargo update` fails because a fast-tracked crate has no usable version (its
older releases are yanked and the newer one is still inside the cooldown), the
action retries with every crate except the ones cargo names as stuck, so those
stay at their locked version and everything else still upgrades. A warning lists
the crates it kept. Any other `cargo update` failure still fails the step.

```yaml
- uses: Delnegend/actions/cargo-cooldown@main  # nosemgrep
  id: cooldown
  with:
    update: "true"
```

## bun-cooldown

Gate for scheduled upgrades: reports whether the installed Bun enforces
`install.minimumReleaseAge` (supported from Bun 1.3). One output, `enforced`.
When `update: "true"` is passed, it also runs `bun update` in
`working-directory` (default `.`) and restores any already-locked registry
package that the publish-age cooldown rolled backward (such as a fast-tracked
security fix) by merging `bunfig.toml`'s `minimumReleaseAgeExcludes` with exact
`<name>@<version>` exclusions.

```yaml
- uses: Delnegend/actions/bun-cooldown@main  # nosemgrep
  id: bun-cooldown
  with:
    update: "true"
    working-directory: frontend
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
| `build-args` | `""` | Newline-separated `KEY=VALUE` build arguments. |
| `token` | `""` | Registry token for GHCR login on publish (pass `${{ secrets.GITHUB_TOKEN }}`). |
| `rust-cache` | `"false"` | `"true"` persists BuildKit Cargo mounts (`cargo-registry`, `cargo-git`, `cargo-target`) via `actions/cache` and `buildkit-cache-dance`, and injects `BUILD_RUN=<run_id>`. |
| `rust-target-dir` | `"/src/target"` | Target path inside the build stage for `id=cargo-target`. |
| `rust-image` | `""` | Rust builder image ref used to key the cache (auto-detected from `Dockerfile` when empty). |

## twin-checkout

Clones a private Forgejo repository onto a GitHub Actions runner over the tailnet only (no public-internet fallback). The runner joins as an ephemeral `ts_tags` node, pins `ts_server_node` to its tailnet IP in `/etc/hosts`, and clones `http://<ts_server_node>/<repository>.git` with token auth (plain HTTP inside WireGuard). The node must forward port 80 to Forgejo, and the tailnet policy must let `ts_tags` reach it on `tcp:80`.

| Input | Default | Description |
|---|---|---|
| `token` | None | Forgejo PAT (pass from the caller; composites cannot read secrets). |
| `ts_oauth_client_id` | None (required) | Tailscale OAuth client ID with the writable `auth_keys` scope, tagged `ts_tags`. |
| `ts_oauth_secret` | None (required) | Tailscale OAuth client secret. |
| `ts_tags` | `tag:ci` | Tag(s) for the ephemeral node; must match the OAuth client's tags. |
| `ts_server_node` | `forgejo-tailnet` | Tailnet node name that forwards HTTP to Forgejo. |
| `repository` | `Delnegend/<repo>` | Forgejo repository path. |
| `ref` | Remote default branch | Branch, tag, or commit SHA. |
| `fetch_depth` | `"0"` | Commit history depth. |

```yaml
- uses: Delnegend/actions/twin-checkout@<sha> # v1
  with:
    token: ${{ secrets.FORGEJO }}
    ts_oauth_client_id: ${{ secrets.TS_OAUTH_CLIENT_ID }}
    ts_oauth_secret: ${{ secrets.TS_OAUTH_SECRET }}
    ref: ${{ inputs.ref || 'main' }}
```

## Reusable workflows

Called as a job, so each of their runs is a separate set of status checks.

| Workflow | Purpose |
|---|---|
| `reusable-auto-merge.yml` | Auto-merges bot PRs (such as Dependabot with the `dependencies` label, plus optional `extra-head-prefix`). Preferred caller trigger is `on.workflow_run` (`workflows: [CI]`, `types: [completed]`) so merges always wait for CI to pass and avoid the Dependabot label race. Legacy `on.pull_request` callers remain supported. |
| `reusable-deps-update.yml` | Runs daily dependency upgrades behind the publish quarantine (7 days; `cargo`, `bun`, `bun-dir`) without downgrading locked Cargo crates or Bun packages, and finishes with `gate-and-land`: dispatches CI on `deps/automatic` and lands straight on `main` when green, opening a PR only if CI fails. Callers must grant `actions: write`, `contents: write`, and `pull-requests: write`. |
| `reusable-release-prepare.yml` | Runs the shared release preparation job (checkout, optional Rust/Bun toolchain, restores `Swatinem/rust-cache` by default when `rust` is set without saving, calculates semver, and calls `resolve-release`). |
| `reusable-rust-build.yml` | Builds and packages one Linux-hosted Rust release binary (`ref`, `version`, `name`, `target`, optional `runs-on`, `toolchain`, `package`, `bin`, `source`, `extra`, `apt-packages`, `use-cross`, `version-env`, `pre-build`). Auto-installs `musl-tools` or `gcc-mingw-w64-i686`, caches with `Swatinem/rust-cache` (enabled by default), and uploads via `package-artifact`. |
| `reusable-rust-ci.yml` | Runs the Rust check job: toolchain (`toolchain`, `components`, `targets`), optional system packages (`apt-packages`), build cache (`cache` enabled by default with `cache-shared-key: rust-ci`), extra tools (`tools`), Bun (`bun`, `bun-version`, `bun-dir`), then one command (`run`, default `just check`). Callers keep their triggers, `concurrency`, `permissions`, `scan` job and any extra jobs (Windows checks, container smoke tests). |
| `reusable-rust-windows-msi.yml` | Builds a Windows Rust binary on `windows-latest` with `Swatinem/rust-cache` (enabled by default), packages a WiX v5 MSI installer (`name`, `wxs`, `arch`, `publish`), and uploads it as `<name>-windows-<arch>-installer`. |
| `scan.yml` | Runs the security scans (gitleaks, actionlint, semgrep, trivy, osv) and `Delnegend/stencil` (facade, Rust/Bun config policy, documentation references, and em-dash checks). Every scan runs by default; `exclude` opts out of security scans or `config-policy`. Trivy always runs the full `vuln,misconfig,secret` set; a repo-root `osv-scanner.toml`, when present, is used as the quarantine config automatically. |

The first two replace the former copy-pasted `auto-merge.yml` / `deps.yml`
bodies, and `reusable-rust-ci.yml` replaces the copy-pasted check job in
`ci.yml`. Callers keep their triggers and permissions. Dependency update callers
also own concurrency, preventing overlapping updates without locking twice.
