---
title: "Case studies: affected-test selection, lane routing, and selective-deps"
description: "Verified CI reductions from affected-test selection, whole-lane routing, and reader-owned selective-deps declarations across open-source and production repositories."
---

# Case studies: affected-test selection, lane routing, and `selective-deps`

These studies measure what happens when a repository stops relying on hand-maintained workflow path lists and instead plans test files and whole CI lanes from its real import graph plus co-located [`selective-deps`](../declarations/README.md) declarations. Every measurement separates elapsed time to the required gate from summed runner-seconds and states which checks still ran.

For the full multi-stage Django monorepo rollout, see [From the trenches: faster, cheaper CI](../documentation/case-study.md).

## Summary of measured outcomes

| Repository & scenario | Before (full) | After (selected / routed) | Reduction | What still ran |
| --- | ---: | ---: | ---: | --- |
| [`pytest-obligation`](benchmarks/2026-10-22.md) · MongoDB test edit | `5m 22s` (`1,602s` runner, `20` jobs) | **`54s`** (**`93s`** runner, **`5`** jobs) | **-83.2%** wall · **-94.2%** runner | Affected MongoDB lane + planner, build, lint, types |
| [`pytest-obligation`](benchmarks/2026-10-22.md) · package README edit | `6m 03s` (`1,691s` runner) | **`20s`** (**`57s`** runner) | **-94.5%** wall · **-96.6%** runner | Distribution build, Twine, installed-wheel smoke, lint, types |
| [`pytest-selective`](benchmarks/2026-10-22-routing.md) · README edit (same-head pair) | `3m 31s` (`627s` runner, `10` jobs) | **`26s`** (**`48s`** runner, **`3`** jobs) | **-87.7%** wall · **-92.3%** runner | Quality, 16 routing contracts, wheel/sdist build, Twine |
| [`pytest-selective` PR #204](https://github.com/gigaverse-app/pytest-selective/pull/204) · CI workflow hardening | `16m 30s` runner (`22` rounded min, `12` jobs) | **`3m 20s`** runner (`5` rounded min, **`4`** jobs) on `main` push | **-79.8%** runner | `select-tests`, `quality`, `distributions`, `Validation gate` |
| [`Due`](benchmarks/2026-10-22.md) · library test edit (main CI) | `6m 03s` (`747s` runner) | **`3m 24s`** (**`388s`** runner) | **-43.8%** wall · **-48.1%** runner | Dependency matrix, standalone export, library controls |
| Anonymized full-stack monorepo (TypeScript + Python + Docker) | `4m 0s` app PR (`5m 3s` full-Docker PR) | **`1m 15s`** app PR · **`2m 27s`** full-Docker PR · **`36s`** post-merge `main` | **-68.8%** app PR · **-51.5%** full PR · **-88.1%** `main` | Affected app/API/E2E lanes + strict aggregate gate |

---

## 1. Whole-lane routing and docs-only skips in `gigaverse-app/pytest-selective`

Planning before pytest collection lets GitHub Actions skip entire matrices and service startups whenever a change cannot reach a lane's declared inputs or import closure — behind a required gate that fails closed if the planner errors.

### Same-head README pair ([2026-10-22 routing benchmark](benchmarks/2026-10-22-routing.md))

On identical PR head `4d571a3` and checked-out merge `918bed9`, editing only a README HTML comment was measured sequentially with selection enabled ([run `39849575401`](https://github.com/gigaverse-app/pytest-selective/actions/runs/39849575401)) and with `test:full` forcing every lane ([run `39849815319`](https://github.com/gigaverse-app/pytest-selective/actions/runs/39849815319)):

| Metric | Full control | Selected | Delta |
| --- | ---: | ---: | ---: |
| Workflow elapsed | `211s` (`3m 31s`) | **`26s`** | **-87.7%** |
| Summed runner-seconds | `627s` | **`48s`** | **-92.3%** |
| Executed jobs | `10` | **`3`** | **-70%** |

The 6 OS/Python test matrix jobs and `pytest-minimum` skipped cleanly, while `quality` (pre-commit, local Markdown links, `actionlint`, 16 routing contracts) and `distributions` (wheel/sdist build, strict Twine, installed-wheel smoke) still ran.

### Dogfooding static gate contracts ([PR #204](https://github.com/gigaverse-app/pytest-selective/pull/204))

Running `ci-esta check-repo --strict` against `pytest-selective` caught two real workflow-contract gaps:
- `.github/workflows/public-actions.yml` omitted an explicit fallback on its gate's `lanes` input (`needs.select-tests.outputs.lanes || '{}'`), leaving fail-closed behavior implicit if the planner errored.
- `.github/workflows/public-actions.yml` and `.github/workflows/pr-title.yml` lacked PR `concurrency` cancellation.

After fixing both in [PR #204](https://github.com/gigaverse-app/pytest-selective/pull/204):
- `ci-esta check-repo --strict` passes with **0 blocking contract violations across 12 workflow files** (checking both `Validation gate` and `Public action gate`).
- On PR #204, full validation ([run `53282818495`](https://github.com/gigaverse-app/pytest-selective/actions/runs/53282818495)) ran `16m 30s` raw runner time (`22` rounded min across `12` jobs); on the post-merge `main` push ([run `53283847085`](https://github.com/gigaverse-app/pytest-selective/actions/runs/53283847085)), unaffected `tests`, `pytest-minimum`, and `Selection contract (Quint)` lanes skipped — finishing in **`3m 20s` (`200s`)** raw runner time (`5` rounded min across `4` jobs, **-79.8%** runner time).
- Live 14-day `ci-esta doctor` across `195` completed runs (`465` jobs, `6h 27m 16s` / `23,236s` total) measured avoidable waste at **`7.0%` (`27m 8s` / `1,628s`)**, all from `waste:same_code` post-merge repeats.

---

## 2. Why `selective-deps` replaces hand-maintained path lists and hash registries

Static import graphs miss files that tests read from disk or execute in subprocesses (YAML workflows, JSON fixtures, SQL schemas, shell scripts, sibling CLIs). Teams usually respond in one of two brittle ways:
1. **Central path lists in `.github/workflows/*.yml`** — they drift silently as files move, causing either hidden missed failures or overly broad "run everything" globs.
2. **Central blob-hash registries (`reviewedReaders`)** — every innocent refactor of a reader forces a hash refresh and breaks unrelated PRs.

[`selective-deps`](../declarations/README.md) (`pip install selective-deps`) solves both by moving declarations next to the code that actually reads the file (`.gv-dependencies.yaml` or `<file>.gv-dependency.yaml`) in a standalone parser (Pydantic + PyYAML only — zero pytest, zero Git):

- **`kind: content` vs. `kind: import` prevents both over-selection and missed regressions.**
  - In `pytest-selective`'s own [`tests/.gv-dependencies.yaml`](https://github.com/gigaverse-app/pytest-selective/blob/main/tests/.gv-dependencies.yaml), `test_repository_hygiene.py` reads `//tests/**/*.py` as text without importing them. Declaring `kind: content` creates leaf `@contents:<path>` nodes so editing a test file does not pull in transitive imports.
  - In `ci-esta`'s [`tests/github_actions/.gv-dependencies.yaml`](https://github.com/gigaverse-app/ci-esta/blob/main/tests/github_actions/.gv-dependencies.yaml), Node/Playwright tests (`bun-selection.test.mjs`, `deployment-observer.test.mjs`, `test-recovery.test.mjs`) spawn Python and `.mjs` scripts in child processes. Declaring `kind: import` makes changes to anything those child scripts import select the parent test automatically — replacing a central hash-pinned registry that previously broke on every reader edit.
- **One schema across Python, Bun/TypeScript, and Rust/Cargo.**
  `pytest-selective` (Python), `ci-esta bun-declarations --strict` (Bun/TypeScript), and `ci-esta cargo-declarations --strict` (Rust/Cargo) all evaluate the exact same `selective-deps` manifest schema and fail loudly (`DependencyDeclarationError`) on malformed YAML, missing owners, or unmatched globs rather than silently skipping tests.
- **Consolidation without boilerplate.**
  `{stem}` pairs sibling test/implementation files in one directory rule, `inputs: []` with a mandatory `reason` records reviewed readers with no repo inputs, and `crowded_sidecars(files)` flags directories ready to consolidate into one `.gv-dependencies.yaml` (as seen in [`gigaverse-app/dry-lint`](https://github.com/gigaverse-app/dry-lint), which declares subprocess, golden-fixture, and contract readers alongside its tests).

---

## 3. Paired multi-lane savings in `pytest-obligation`, `Due`, and `dry-lint`

### `pytest-obligation` and `Due` ([2026-10-22 paired measurements](benchmarks/2026-10-22.md))

Each pair changed only a comment on the same PR head and checked-out merge commit so test behavior stayed identical while lane routing differed:

| Scenario | Full elapsed | Selected elapsed | Full runner-s | Selected runner-s | Runner reduction |
| --- | ---: | ---: | ---: | ---: | ---: |
| `pytest-obligation` MongoDB test | `322s` (`5m 22s`) | **`54s`** | `1,602s` | **`93s`** | **-94.2%** |
| `pytest-obligation` package README | `363s` (`6m 03s`) | **`20s`** | `1,691s` | **`57s`** | **-96.6%** |
| `Due` library test (main CI) | `363s` (`6m 03s`) | **`204s`** | `747s` | **`388s`** | **-48.1%** |
| `Due` CI + skipped widget workflow | `1,465s`* | **`204s`** | `3,700s` | **`401s`** | **-89.2%** |

<sub>*The full `Due` widget control included a `624s` Chromium/system-dependency installation outlier; keep the `363s → 204s` main-CI reduction separate from avoiding widget setup variance.</sub>

During the `Due` audit, replaying real Git snapshots also **repaired a missing dependency**: a shared integration subprocess helper previously selected only integration tests even though the widget benchmark executed it. Making the dependency explicit preserved coverage when widget routing narrowed.

### `gigaverse-app/dry-lint` & `gigaverse-app/ci-esta` (lane routing + evidence reuse)

When whole-lane routing (`plan-work` / `plan-lanes`) is paired with CI-esta's post-merge evidence reuse, repositories eliminate both unrelated lanes on PRs and redundant re-runs after merge:

- **`gigaverse-app/dry-lint`** ([PR #259](https://github.com/gigaverse-app/dry-lint/pull/259)): 14-day history showed **`2,343s`** (`77` billed min across 5 merges = `23%` of total CI) spent re-running identical passing PR jobs after merge. Wiring `resolve-lane-evidence@v1` (`reuse-after-merge: 'true'`) alongside its existing `plan-work@v1` lane planner dropped the post-merge `main` push from `3m 48s` (`398s` runner time on [PR #258](https://github.com/gigaverse-app/dry-lint/actions/runs/50931619884)) and `4m 20s` (`554s` on PR #259) down to **`49s`** to `Validation gate` (**`59s`** runner time across `4` jobs on [run `53219306488`](https://github.com/gigaverse-app/dry-lint/actions/runs/53219306488)), while intentionally keeping its `dry-lint on itself` ledger job running on `main`.
- **`gigaverse-app/ci-esta`** ([PR #423](https://github.com/gigaverse-app/ci-esta/pull/423), [PR #432](https://github.com/gigaverse-app/ci-esta/pull/432)): Full PR runs took `3m 55s`–`4m 25s` (`632s`–`739s` runner time). Reusing all 4 proven heavy lanes cut same-PR pushes to **`1m 19s`** (`102s` runner time, **-83.9%**) and post-merge `main` runs to **`58s`–`1m 04s`** (`52s`–`58s` runner time, **-93.0%**), lowering 14-day `doctor` waste across `199` runs to **`2.6%`**.

---

## 4. Anonymized Production Full-Stack Monorepo (TypeScript + Python + Docker)

A multi-language production monorepo combining TypeScript frontend/backend tests, Python services, PostgreSQL-backed API and Chromium E2E suites, and a multi-stage Docker build combined per-lane input planning with CI-esta runtime optimizations:

| Workflow path / job | Before | After | Measured delta |
| --- | ---: | ---: | ---: |
| App PR wall clock (Docker preview skipped via per-lane `lanes-config`) | `4m 0s` | **`1m 15s`** | **-68.8%** |
| Full-Docker PR wall clock | `5m 3s` | **`2m 27s`** | **-51.5%** |
| Post-merge `main` wall clock (all 5 lanes reused in `0s`) | `5m 3s` | **`36s`** | **-88.1%** |
| API tests (`setup-native-postgres@v1` vs. Docker `services: postgres:15`) | `73s` | **`48s`** | **-34%** (`-25s`) |
| Chromium E2E (`setup-native-postgres@v1` vs. Docker `services: postgres:15`) | `85s` | **`55s`** | **-35%** (`-30s`) |
| Staging Docker image build (fixed `type=gha` + `docker-stage-key@v1`) | `260s` | **`28s`** | **-89%** (total Docker job `3m 29s` / `5m 15s` → **`1m 46s`**) |

Before turning on per-lane skipping and reuse in production, the team validated proposed lane input boundaries against saved historical runs using counterfactual replay (`ci-esta replay --strict`) so no lane boundary would silently hide a real past failure.

---

## Verify selection and declarations in your own repository

```bash
# 1. Inspect why pytest-selective chose each test file on a local edit
uv run pytest --selective --selective-explain

# 2. Check lane routing contracts in CI
python -m pytest_selective.ci --repo . --config .github/test-lanes.json --base origin/main --head HEAD

# 3. Validate non-Python / polyglot selective-deps manifests
ci-esta bun-declarations --strict
ci-esta cargo-declarations --strict
```

See [Skip unrelated CI jobs safely](tutorials/skip-unrelated-ci.md), [Declare file inputs with sidecars](tutorials/sidecar-dependencies.md), [Portable declarations for any language](../declarations/README.md), [Diagnose broad selections](selection-health.md), [Set up CI selection](ci.md), [Configuration reference](configuration.md), and [Guarantees and limits](evidence.md).
