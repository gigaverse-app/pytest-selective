# Configure Python test impact analysis

The planner needs Python 3.11+ and Git 2.24+. Use an interpreter at least as new
as your source syntax. It does not need your application dependencies. Your test
runner can use a separate environment.

## Declare the repository layout

Create `.github/test-impact.json`:

```json
{
  "module_roots": ["src", "."],
  "test_roots": ["tests"]
}
```

Paths are repository-relative, with forward slashes. Module roots are directories
containing import packages. Imports also resolve from every directory pytest's default import mode puts
on `sys.path`: the first directory above each test module and conftest without an `__init__.py`. Test roots must include every suite you intend to
select. The default filenames are `test_*.py`, `*_test.py`, `*_tests.py`, and
`tests.py`; configure
`test_patterns` for a different collection policy.

Every `--config` (`affected`, `explain`, `fingerprints`, `audit`, `run` and the rest) also accepts a
[lane config](ci.md) such as `.github/test-lanes.json`: it uses the lane config's `graph`, with its
top-level `global_inputs` when declared. Pass the lane config itself rather than a copy of its graph,
so a later `graph.pytest_policy` refresh is always the one in use.

## Review and record collection policy

If your repository has `pyproject.toml`, `pytest.ini`, a `tox.ini` with a `[pytest]`
section, or a `setup.cfg` with a `[tool:pytest]` section, record its committed
pytest-policy fingerprints. A `pyproject.toml` or `pytest.ini` with no pytest settings
still has a fingerprint, because pytest can still choose it. This review prevents a new
collection rule from silently invalidating the inventory.

```bash
pytest-selective fingerprints --config .github/test-impact.json \
  --head HEAD --output pytest-fingerprints.json
```

Copy the resulting JSON object into the `pytest_policy` key in your config:

```python
import json
from pathlib import Path

path = Path(".github/test-impact.json")
config = json.loads(path.read_text())
config["pytest_policy"] = json.loads(Path("pytest-fingerprints.json").read_text())
path.write_text(json.dumps(config, indent=2) + "\n")
```

Review custom `python_files`, collection hooks, plugin loading, and test roots
before accepting fingerprints. Commit the config, delete the temporary fingerprint
file, and commit application changes before planning. When collection settings
change, review them and refresh fingerprints against the new committed head.
The CLI reports unreviewed policy as an operational failure; the composite action
runs the complete configured roots.

## Declare inputs that imports cannot describe

Start with the [sidecar tutorial](tutorials/sidecar-dependencies.md) for a runnable
fixture example, directory manifests, dependency comments, and dynamic Python inputs.

A read that names a tracked file by literal path, such as `open("data/prices.json")` or
`(Path(__file__).parent / "prices.json").read_text()`, is followed automatically as a content read.
A string that only names a tracked file, such as a routing test's `("bench.py", ...)` row, adds no
edge: a dotted string is followed as a possible module name (a patch target, a plugin) only when it
names no tracked file, from the repository root or beside its reader.
For a path that is computed, or built from several parts, add a reader-owned comment:

```python
# gv:test-dependency: tests/data/prices.json
```

Or create `tests/test_prices.py.gv-dependency.yaml` beside its owner:

```yaml
dependencies:
  - inputs: ["//tests/data/prices.json"]
    kind: content
    reason: The test reads the expected prices as JSON.
```

Sidecar inputs are relative to the sidecar directory; `//` starts at the repository
root. `content` follows the file's bytes; `import` also follows its dependencies.
The default is `import`. Inputs must match tracked files. Invalid patterns,
missing matches, duplicate YAML keys, and aliases are errors to repair.

For repeated conventions, a directory `.gv-dependencies.yaml` can match `readers`
and set `relative_to: reader`: each unanchored input then resolves beside each
matched reader. The default remains `relative_to: manifest`, and `//` always
anchors at the repository root. This keeps sibling readers' inputs separate;
see [shared conventions](tutorials/sidecar-dependencies.md#share-a-convention-without-sharing-every-input).
An input containing `{stem}` resolves to each reader's file name before its first
dot, pairing `x.test.mjs` with `x.mjs` in one rule. A rule with `inputs: []` and a
required `reason` records readers reviewed as having no repository inputs. See
[sibling pairs](tutorials/sidecar-dependencies.md#pair-each-reader-with-its-own-sibling)
and [reviewed readers](tutorials/sidecar-dependencies.md#record-a-reviewed-reader-with-no-repository-inputs).

Declare lock files, environment manifests, and other suite-wide inputs explicitly:

```json
{
  "readers": ["tests/*.py"],
  "inputs": ["uv.lock", "pyproject.toml"],
  "kind": "content",
  "reason": "All tests use this dependency environment."
}
```

Add that rule to the configuration's `dependencies` array and adapt the reader
patterns to your actual inventory. Central-rule reader patterns use shell-style
matching: here `*` also covers nested paths under `tests/`. Common lockfiles, dependency manifests and pytest configuration already belong
to the default `global_inputs`. Keep those defaults unless you have reviewed a
narrower environment contract; these reader-specific rules are for additional
inputs. Other non-Python files are not automatically global inputs. Plugins named by `-p NAME` in a pytest configuration's `addopts` are global modules automatically, and so are the project's own `pytest11` entry points (`[project.entry-points.pytest11]` or `[tool.poetry.plugins.pytest11]` in any tracked `pyproject.toml`) whose module is a tracked file. An entry point stays global unless every pytest configuration disables it, with `-p no:NAME` (`NAME` is the entry point's name) or `--disable-plugin-autoload` in `addopts`. Plugins passed only on the command line or in `PYTEST_ADDOPTS`, and `PYTEST_DISABLE_PLUGIN_AUTOLOAD`, are not visible to the planner. Use `global_modules` for those and other modules loaded by every test and
`always_run` for explicit canary test paths. Retain full-suite checkpoints.

### A project's own version

A release commit changes `[project].version` and the project's own entry in `uv.lock`,
and installs nothing different. When those are the only differences in a changed
`pyproject.toml` or `uv.lock` (`[tool.poetry].version` counts too), the file does not
select every test. It selects the tests that reach:

- a file that declares the changed file as an input. A `conftest.py` declaration means
  "the whole run uses this environment" and does not count by itself;
- any Python file, `conftest.py` included, whose code names `pyproject.toml` or
  `uv.lock` in a string. Comments and docstrings do not count.

This is automatic for a project that `uv.lock` records as `virtual`. uv does not install
such a project, so its version is visible only to code that reads these files. A project
that may be installed (`editable`, or with no `uv.lock` entry) keeps selecting every
test, because any installed package can read its version from package metadata without
naming it. After checking that no test depends on that, opt in:

```json
{ "narrow_installed_version": true }
```

Tests that reach a use of `importlib.metadata`, `importlib_metadata`, `pkg_resources` or
click's `version_option` are then selected as well.

Any other difference keeps the ordinary behavior: a dependency, `requires-python`, tool
settings, another package's entry, a changed source type, an unparseable, added or removed
file, or a lock whose version for the project is not exactly the manifest's. (uv normalizes
a prerelease such as `1.0.0-rc.1` to `1.0.0rc1`, so that bump still runs everything.)

Two readers cannot be seen: Python that assembles the file name at run time, and a
non-Python script that reads the file. Declare the input beside the test that uses them.
Lanes planned by `plan-lanes` still treat the changed file as a global input.

## Split a slow test file between shards

The shard planner assigns whole files, so one file with a slow parametrized test sets the
time of the slowest shard. Name such files, with the most parts each may have:

```json
{
  "split_files": {
    "tests/contracts/test_checkout.py": 4,
    "tests/slow/**": 2
  }
}
```

An exact path wins over a glob, so `1` keeps one file whole; among matching globs the
smallest number wins. Pass the mapping to the planner: `plan_shards(..., exact_files=True,
split_files=config.split_files)`. A file is divided only when that lowers the predicted
slowest shard, with as few parts as that takes. `affected --github-output` reads the same
setting when it sizes `shard_count`, and counts only shards the parts will fill.

`group-N.txt` still lists plain paths. A shard that runs part of a file also gets
`group-N.args`, with one pytest argument per line:

```text
--selective-part=tests/contracts/test_checkout.py=2/4
```

Pass those arguments beside the paths:

```python
arguments = Path(f"splits/group-{index}.args")
extra = arguments.read_text().splitlines() if arguments.exists() else []
subprocess.run([sys.executable, "-m", "pytest", *paths, *extra])
```

A shard that ignores its `.args` file runs the whole file: the work repeats, and nothing is
lost.

**Split only when each part's setup is small.** Every part repeats the file's collection, its
imports and its module, class and session fixtures. Two parts of a file with setup `S` and cases `C`
take `S + C/2` each at best, and `2S + C` of machine time together. When `S` is most of the file, the
slowest shard barely improves and the total grows, so share or shorten the setup instead. The planner
cannot warn you: it sees case durations, which do not show how much of a file is repeated setup.

**How no case is lost.** The plan names a part and never the cases in it. Each session
collects the whole file, applies `-k`, `-m` and other filters, sorts the remaining case IDs
and keeps every Nth one. A new, renamed or unmeasured case is therefore in exactly one part,
and collection order does not matter. Durations only decide how many parts to plan. A part
left with no case succeeds, while a filter that matches nothing in the whole file still ends
with pytest's exit code 5.

**Requirements for a file you list:**

- Cases must not depend on the order within the file, or on state another case left.
- Module, class and session fixtures run once per part, so their cost repeats.
- Every shard must run the same revision with the same filters, and case IDs must be the same
  in every process. An ID built from a random value or from an unordered set of objects without
  useful IDs breaks this. `--lf` and `--stepwise` choose cases from one machine's history, so
  they are refused.
- pytest must load this plugin. With `-p no:selective`, or plugin autoload disabled, pytest
  rejects the argument instead of running the wrong cases.

For a [pytest-quint-connect](https://github.com/gigaverse-app/pytest-quint-connect) contract,
which does not run under pytest-xdist, parts are the way to spread one contract over several
processes. Each part's receipt says `partial`, and `--quint-require-complete` fails a session
that ran only part of a contract, so leave that flag off the parts and check completeness
over all of them together.

If any selected test module registers plugins, the planner keeps everything in one session as
before, and divides nothing. The terminal summary and a JUnit suite property
(`pytest-selective.part`) name the part, so a tool learning durations can tell it from the
whole file. The property gives the file's path from pytest's root directory, as its cases do. Upgrade every tool that reads the configuration before adding `split_files`: an
older release rejects the unknown key.

## Explain and audit

```bash
pytest-selective affected --config .github/test-impact.json --base origin/main \
  --output selection.json --explanation-output explanation.json
pytest-selective explain --config .github/test-impact.json \
  --test tests/test_prices.py --source src/shop/prices.py
```

To record real file reads, install the optional extra in the Python 3.11+ test
environment and run a representative suite:

```bash
pip install "pytest-selective[audit]"
pytest -p pytest_selective.impact_audit_plugin --impact-audit-dir impact-audit
pytest-selective audit --config .github/test-impact.json --records impact-audit
```

Audit results cover executed paths, not every possible execution. Declare missing
edges at their readers. See [evidence and limitations](evidence.md).

### Write the missing declarations

A failing audit already shows the fix. After the `test -> input` lines it prints,
for each reading test, the sidecar to create (or the rules to append to the one it
has), the two commands that would write them for you, and a link here. The step
summary repeats the same YAML. On GitHub Actions each reading test file also gets
one error annotation, so the check's page names the file to declare it in without
opening the log. The exit code is unchanged: 2 while any read is undeclared.

`audit --write-declarations` writes a rule for every undeclared read into the
reading test's sidecar, `<test>.gv-dependency.yaml`, creating it or appending to
the one it already has:

```bash
pytest-selective audit --config .github/test-impact.json --records impact-audit   --write-declarations
pytest-selective audit --config .github/test-impact.json --records impact-audit   --working-tree   # confirms nothing is left before you commit
```

```yaml
dependencies:
  - inputs:
      - "//examples/backgrounds/**"
      - "//examples/gold.toml"
    kind: content
    reason: "Read at runtime; recorded by pytest-selective audit --write-declarations."
  - inputs:
      - "//scripts/replay_coverage.py"
    kind: import
    reason: "Loaded or run outside the test's imports; recorded by pytest-selective audit --write-declarations."
```

- A Python input becomes an `import` rule: a test that runs a script in a
  subprocess also depends on what the script imports. Any other input becomes a
  `content` rule. Review the kind where the test only reads Python as text.
- Several reads in one directory become `<directory>/**` only when the test read
  every tracked file under it, so the glob claims nothing the run did not see.
  It also covers files added there later.
- Every pattern must match a tracked file at the audited revision. A path the
  pattern language cannot express (for example one containing `[`) is printed as
  `not declared` and the command exits 2.
- Appending keeps an existing sidecar's text and comments. When the result would
  not parse to exactly the old rules plus the new ones, the file is left alone
  and the rules are printed for you to add by hand.

The command prints each sidecar and pattern it wrote and exits 0 when every
undeclared read was declared. The files are in the working tree, so the plain
audit (which reads `--head`) still reports them until you commit; use
`--working-tree` to check first. Prefer a hand-written comment or directory
manifest where it reads better; the writer only removes the transcription step.

Audit discovery uses the requested repository even when a calling Git hook exports
location variables for another checkout. It shares repository isolation with the
planner and expansion guard.

### Type-check scope roots

For `typecheck-scope`, omitting the checker's `include` list or setting it to `["."]`
includes the repository. A trailing slash is accepted. Changed files and their
affected importers still participate; excludes continue to limit the checker scope.
Unsupported checker patterns retain the full-check fallback.

### Custom and nested pytest configuration

The policy fingerprints cover conventional pytest configuration names, including
`pytest.toml`, `.pytest.toml`, `.pytest.ini` and nested candidates. Empty candidates
are included because their presence can change pytest's root and precedence. A
`tox.ini` without `[pytest]` and a `setup.cfg` without `[tool:pytest]` are not: pytest
skips them. Adding that section later changes the fingerprints and needs a review.
Releases up to 1.1.1 recorded such a file as the hash of an empty policy; that entry
is still accepted and needs no refresh.
Changes require reviewing and refreshing `pytest_policy`; until then planning
fails safely and the CI action runs the complete configured roots.

If your test command uses `pytest -c ci/custom.conf`, add
`"pytest_config_files": ["ci/custom.conf"]` to the selector config **before**
running `fingerprints`. These are literal repository-relative POSIX paths, not
globs. Their complete contents are fingerprinted, and plugin references prevent
unsafe dependency-pin narrowing. Missing declared files cannot prove selection.
Keep environment options, dynamically generated configuration and files outside
the repository covered by explicit whole-lane inputs/full execution.

## Analysis cache

The graph cache also stores source analysis for `name_scoped_modules`. It reuses
whether a file reads the changed names, accesses the configured settings object,
or reads names dynamically. Records are keyed by the Git blob, analyzer and Python
versions, changed names, module path and resolved names, accessors, and importer
packages. Changing any of those inputs recomputes the affected records. Dependency
declarations and reachability still use the current snapshots and configuration.

Records survive cache restore and process restart. Missing, damaged or malformed
records are recomputed from Git. Closing the cache retains at most 10,000 of these
records, separately from parsed-source and graph retention. Deleting the cache
changes performance only. Within a process, up to four module indexes are reused
when their complete file inventories, roots and symlinks match.
