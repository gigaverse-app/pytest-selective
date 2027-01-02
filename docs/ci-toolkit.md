# CI selection, caching and critical paths

This repository uses pytest-selective to decide which complete validation lanes
are affected. Routing regressions run in the `tests` lane, and package build and
metadata checks run in the `package` lane, whose inputs include the README and
LICENSE embedded in the distributions. Documentation pages and the Read the
Docs requirements are not test-environment inputs: `graph.global_inputs` names
the real environment files, so a documentation-only change runs no lane. An aggregate
`Validation gate` checks every prerequisite and accepts a skipped runtime lane
only when the planner explicitly returned boolean `false` for its inputs.

The completed-run CI-esta observer reads that stable gate, rather than optional
matrix cells. It computes the observed dependency chain, execution-only critical
path and execution slack from the source workflow's `needs` graph. Its separate
job cannot delay validation. The report distinguishes execution time from delays
after prerequisites; those delays are not all runner queue time.

Ordinary environment setup uses the shared exact `.venv` cache. The key includes
Python, platform, workspace manifests and install groups. Restores are checked
and followed by locked synchronization; unusable environments are rebuilt.
Specialized upstream application setup remains in its owning lane. Cache and
selection results are separate measurements, not interchangeable savings.

First-attempt PR pushes supersede earlier work on that PR. Main, manual runs and
explicit reruns retain independent concurrency groups. Full main/manual and
`test:full` validation remain available. Required conformance validators and
package-only compatibility checks remain attached to their lanes.

The tests lane reuses earlier proof. Each of its seven jobs (six Python × OS cells
and `pytest-minimum`) ends with a CI-esta per-lane completion receipt bound to its
declared inputs in [.github/ci-lanes.json](../.github/ci-lanes.json) and the
selected test files. When every one of them already passed on a first attempt
for identical inputs and selection, `select-tests` reports the lane as `false`
and its jobs do not start. That happens after a squash merge of an up-to-date
PR, on a version-only release PR, and on a PR push that changes nothing the
tests read. A `PR evidence #N head SHA` step ties each PR run to its pull
request, because GitHub often leaves that link out. The distribution smoke test
still follows the plan before reuse (`planned`), and partial proof runs the
whole lane. The contract lane works the same way with its own per-lane receipt
and scoped inputs in `.github/ci-lanes.json` (covering `contracts/selection/`
inputs and `verified-report.md`, while excluding unrelated docs and READMEs).

CI-esta decides admission: each evidence step gets the planned lanes and
`lane-keys`, the keys of every job a lane gates, and reports `admitted-lanes`.
The contract step chains on the tests step's result. `ci-esta check-workflow`
then proves `lane-keys` name every job each lane gates, matrix cells included,
so a newly added cell can never be skipped as proven.

The unconditional CI job runs `ci-esta check-workflow` against this workflow and
lane configuration, so renamed lanes or omitted metadata prerequisites cannot
silently change what the aggregate gate means.

For adoption in another repository, follow CI-esta's
[optimization guide](https://github.com/gigaverse-app/ci-esta/blob/main/docs/ci-optimization.md),
[cache tutorial](https://github.com/gigaverse-app/ci-esta/blob/main/docs/environment-cache.md),
[selected-gate contract](https://github.com/gigaverse-app/ci-esta/blob/main/docs/selected-gates.md)
and [critical-path guide](https://github.com/gigaverse-app/ci-esta/blob/main/docs/critical-path.md).
Compare matched successful runs, record cold/warm cache states, and retain raw
run identities before making a numerical performance claim.


## Learn from the tests that ran

The primary test lane retains JUnit and per-file timing hints using CI-esta's
shared `learn-test-timings` action. Artifacts are separate for each dependency,
Python or OS variant. Due records the integration suite; obligation records its
framework-free core matrix. Existing conformance and coverage checks remain.

Download a successful artifact and use `ci-esta-pytest plan --durations
.ci-test-durations.json --test-root tests --shards 4 --exact-files --output-dir
splits`, substituting this project's actual test roots. Unknown files remain in
the plan. These hints affect scheduling only and cannot grant a passing result.
Follow the [timing feedback tutorial](https://github.com/gigaverse-app/ci-esta/blob/main/docs/learned-test-timings.md)
for execution, empty shards and per-service isolation. Compare the existing
parallel strategy before adding hosted runners.

## Report impact and avoid label-only reruns

The observer uses CI-esta's impact-first report: execution/selection evidence is
visible before timing diagnostics, and the Gantt stays collapsed. Historical
benchmark pairs can be declared with exact run/attempt/head references through
`impact-comparisons-json`; CI-esta obtains their durations from GitHub. Follow the
[measured-impact recipe](https://github.com/gigaverse-app/ci-esta/blob/main/docs/measured-impact.md).
Never turn the fraction of files or lanes skipped into a measured time saving.

Ordinary label edits no longer launch the CI validation workflows. Add `test:full`
before the next code update to force full validation, or use a manual dispatch
for immediate full execution. A PR/push rerun preserves selection and uses the
original event payload; adding a label afterward may not change that payload. Ordinary PRs and main pushes
use dependency selection, including for contract and installed-package tests.
Unreferenced documentation runs zero tests; explicit full checkpoints and
failed-planning fallbacks retain complete coverage and required gates.
The Python graph remains owned by pytest-selective; Bun reporting requires no
Python selector and does not belong in this repository's runtime.
