# Publishing pytest-selective

The release contains `pytest-selective` and its lightweight
`selective-deps` companion at the same version. Release Please
updates both project versions and lock entries. CI builds, validates and installs
both wheel/sdist pairs; Publish uploads those tested artifacts together.

Before the first companion release, register its PyPI Trusted Publisher with
owner `gigaverse-app`, repository `pytest-selective`, workflow `release.yml` and
environment `pypi`, matching the existing project. This is required provisioning;
a green build alone does not establish publication access for the new project.

The distribution is `pytest-selective`; imports use `pytest_selective`.
The version has one source of truth: `[project].version` in `pyproject.toml`.

## One-time PyPI setup

The workflow uses [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/using-a-publisher/)
with GitHub OIDC, so no long-lived PyPI API token belongs in GitHub secrets.
A PyPI project owner must register this publisher (or a pending publisher for
the first release):

| Field | Value |
| --- | --- |
| PyPI project | Register each separately: `pytest-selective` and `selective-deps` |
| GitHub owner | `gigaverse-app` |
| Repository | `pytest-selective` |
| Workflow filename | `release.yml` |
| Environment | `pypi` |

Use [pending publishers](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
if the project does not exist. This registration happens in the owner's PyPI
account; committing a workflow does not create that trust relationship.

Create the GitHub `pypi` environment and restrict it to release tags (`v*`). Add
required reviewers according to your maintainer policy. Only the publishing job
receives `id-token: write`; it downloads already-tested artifacts and does not
check out or build source with that permission.

## Prepare and publish

1. Let Release Please open or update the release PR, which updates the version,
   changelog and both workspace package entries in `uv.lock`.
2. Require green CI and review the uploaded evidence. When CI-esta verifies
   a lockstep workspace version bump, the PR keeps quality checks and validates
   the version and README in each wheel and source archive. A missing workspace
   profile, an unverified diff, a rerun or `test:full` restores normal planning.
   The release workflow still runs the cross-platform tests and installation checks.
3. Merge the release PR when ready to publish. After successful main CI,
   Release Please creates tag `v<version>` and publishes its GitHub release.
4. `release.yml` verifies that the tag exactly matches the package version,
   reruns the reusable CI workflow on that revision, and publishes its tested
   wheel and sdist with attestations through the `pypi` environment.
5. Verify the package page and install the exact released version in a clean
   environment: `pip install 'pytest-selective==<version>'`. Check
   `pytest-selective --help` and run the tutorial using that installation.

After a normal release publishes successfully, the workflow advances the
Actions tag `v1`. The Actions API version is independent of the Python package
version: publishing Python `0.x.y` does not prevent updating Actions `v1`.
Consumers deliberately use `actions/NAME@v1` as a moving target. Change the
Actions major only when deliberately establishing a new Actions API line.
Package requirements use their own compatible ranges, such as
`pytest-selective>=1.0,<2`; lockfiles retain resolved versions and artifact
hashes. Prereleases do not advance the Actions tag.

## Transition to Python 1.x

Request the first stable release with a one-time `Release-As: 1.0.0` footer in
the merged commit. Preserve that footer in the squash message. Release Please
then updates `pyproject.toml`, `uv.lock`, the manifest and changelog together in
its normal release PR. Do not keep a permanent `release-as` override, which
would interfere with subsequent automatic version bumps.

The package's stable-version transition keeps the current CLI, imports and
Actions inputs. `v1.0.0` is the immutable package tag; `v1` remains the moving
Actions compatibility tag and advances only after successful PyPI publication.
Existing `0.4.x` pins remain installable. Consumers that want the new package
must allow 1.x in their dependency range; CI-esta accepts both the existing
published 0.4.2 and 1.x while retaining its tested lockfile.

Before merging the 1.0 release PR, verify the Publish caller grants all
permissions requested by reusable CI. In particular, the Quint report requests
`pull-requests: write`; GitHub checks that grant even on release tags. Keep
OIDC permission confined to the separate `pypi` upload job. The 0.4.3 GitHub
release failed at workflow startup, before PyPI upload or movement of `v1`;
leave that immutable tag intact and publish the corrected pipeline as 1.0.0.

For an Actions-only publication, advance `v1` to the exact reviewed main commit
after its complete CI passes. This updates the Git tag without creating a GitHub
release or invoking PyPI publication. Do not move immutable package release tags.

Manual dispatch is available for a version-matching **tag**, not a branch. PyPI
uploads are sequential, so publication can fail after uploading only some of
the four archives. Resolve the reported failure, then rerun the failed Publish
jobs to reuse their tested distribution artifact. Existing files are skipped;
the remaining uploads must succeed before the Actions tag advances. Verify all
four files on PyPI before treating publication as complete. Published versions
are immutable; fix release defects with a new version and document any yanked
release.

The first 1.7.0 publication uploaded the main wheel, then PyPI rejected the new
companion project, then named `pytest-selective-declarations`, because its pending
publisher was missing. The companion is now named `selective-deps`; register that
name only. That tag predates
retry support. Register the companion publisher and publish the next patch
through Release Please; do not move the 1.7.0 tag. Both projects need their wheel
and source archive, and the companion must install without pytest or the full
selector.

## After the first release

Replace the README's provisional Git install command with
`pip install pytest-selective` for normal releases (use `--pre` only while
prereleases are the only available versions). Add a live
PyPI version badge linked to the project page once the package is available.
Keep the Git source-install alternative. Do not claim PyPI availability or show
a success badge before verifying the published artifact.

## Conventional Commits to PyPI

[Release Please](https://github.com/googleapis/release-please-action) owns version
calculation and the release PR. `.github/workflows/release-please.yml` runs after
successful push CI on the current `main` head. Ordinary feature/fix merges update
the pending release PR; merging that PR is the publishing decision.

| Commit header | Version change |
| --- | --- |
| `fix:`, `perf:`, `revert:` | Patch, such as 0.1.2 to 0.1.3 |
| `feat:` | Minor, such as 0.1.2 to 0.2.0 |
| `feat!:`, `fix!:`, or a `BREAKING CHANGE:` footer | Minor below 1.0; major at 1.0 and later |
| `docs:`, `style:`, `refactor:`, `test:`, `build:`, `ci:`, `chore:` without breaking changes | No release on their own |

Squash with the checked PR title and retain breaking-change details in the body.
No automatic publishing happens just because an ordinary feature PR merges.

```text
Conventional Commit -> successful main CI -> Release Please release PR
Maintainer merges release PR -> successful main CI -> tag + GitHub release
GitHub release -> Publish -> exact-tag full CI -> tested artifacts -> PyPI OIDC
```

The Python release strategy updates `pyproject.toml` and `CHANGELOG.md`; its
standard TOML extra-file updater changes only this project's version in
`uv.lock`. Dependency versions are not upgraded. The manifest starts at the
existing published version, and `bootstrap-sha` bounds the first release's
history to that release commit.

## Release automation setup and recovery

The `release-automation` environment permits only the `main` branch. Share the
existing organization `GV_CI_CROSS_REPO_TOKEN` secret with this repository;
the credential needs Contents and Pull requests write access. It creates release
PRs and GitHub releases so their events trigger the normal CI and Publish
workflows. Do not replace it with `GITHUB_TOKEN`, which suppresses those events.
The existing `pypi` environment remains restricted to `v*` tags.

PyPI authentication remains [Trusted Publishing](https://docs.pypi.org/trusted-publishers/using-a-publisher/):
no PyPI API token is stored. The publisher identity remains this repository's
`release.yml` workflow and `pypi` environment. Only its isolated upload job
receives `id-token: write`.

If release preparation fails, fix the cause and rerun the successful main CI run
to trigger Release Please again. If publication fails after a tag was created,
rerun the failed Publish run, or dispatch Publish on that exact `v<version>`
tag. It rechecks the tag/version match and full CI before uploading. Never move
an existing full release tag or reuse a published version for changed contents.
Prereleases remain a deliberate manual version/tag/release path; this automation
proposes normal SemVer releases.
