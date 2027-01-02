# Replaying 50 `pydantic-ai` commits, 2027-01-02

Why a library whose `conftest.py` imports its barrels selects every test so often, and how much of that can be
narrowed safely. The answer for this repository is none of it. These are planner selections, not CI times: no `pydantic-ai` test ran.

## Method

The last 50 non-merge commits of an adoption branch of [`pydantic/pydantic-ai`](https://github.com/pydantic/pydantic-ai)
ending at `3c8754291` were each planned against their parent, with that branch's `.github/ci-lanes.json` graph and
global inputs. The pytest fingerprints were computed per revision, so no commit fell back for a stale one. The four newest
commits are the adoption itself; the other 46 are upstream's. "Before" is pytest-selective at `7427970`.

To attribute a full selection, the head graph was rebuilt with one kind of edge removed at a time: imports under
`TYPE_CHECKING`, imports inside functions, and dotted strings.

## Why 30 of 50 commits selected every test

| Cause | Commits | Can it be dropped? |
| --- | ---: | --- |
| The file loads when `tests/conftest.py` loads (278 files do) | 9 | No: an error in it fails every test |
| The file loads with another session-wide file, or is imported by one | 7 | No, for the same reason |
| Only function-local imports connect the file to every test | 7 | Not provably, see below |
| A dotted string connects the file to every test | 2 | No: lazy loaders keep such tables |
| A global input changed (workflow, selector configuration) | 2 | No, by declaration |
| The root `conftest.py` changed | 1 | No |
| The manifest declaring a session-wide conftest's inputs changed | 1 | Not attempted |
| A test module that declares `pytest_plugins` changed | 1 | Not here: session hooks can read its tests, see below |

`TYPE_CHECKING` imports account for none of them: removing every such edge leaves all 30 selections full.

## Result

| | Before | After |
| --- | ---: | ---: |
| Commits selecting every test | 30 | 30 |
| Commits selecting fewer | 20 (40%) | 20 (40%) |
| Test files selected, summed over 50 commits | 43,664 | 43,664 |
| `9132b3450`, one test body in `tests/test_cost_guards.py` | 1,450 | 1,450 |
| `models/groq.py` edited | 1,451 | 1,451 |
| A test added to a plugin-declaring test module | 1,451 for all 11 modules | 1,451 for all 11 modules |

Every commit selects exactly the files it selected before.

## Why the `pytest_plugins` rule narrows nothing here

pytest-selective can select only the registering modules when a `test_*` body in one of them changes
([the conditions](../ci.md#parser-resources-and-plugin-registration)). Two of those conditions fail in this repository,
and either is enough:

- **Session hooks can read the tests.** `tests/conftest.py` defines `pytest_collection_modifyitems` and a fixture that
  reads `request.session.items`. This alone keeps all 11 modules whole.
- **10 of the 11 modules run more than the allow-list permits.** They subscript a type (`Callable[..., X]`), use
  `@dataclass`, call `try_import()` or `find_spec()`, or read `sys.executable` in a parameter list. Only
  `tests/test_assert_prewarm.py` passes.

Replaying with the hook condition switched off also gives 30 full selections, because `tests/test_cost_guards.py` is
one of the 10.

Two earlier drafts of the rule searched the loading code for known ways to reach a function and kept the rest. They
narrowed `9132b3450` to 11 files, for 29 full selections and 42,225 files in total. Review found changes those drafts would have
missed, such as a function reached through `__globals__`, so that gain was not safe to keep.

## Why `models/groq.py` still selects every test

`tests/conftest.py` imports it inside its `model` fixture, and without that fixture the shortest path is
`tests/test_usage_limits.py` → `pydantic_ai/models/__init__.py` → `pydantic_ai/models/groq.py`, the import inside
`infer_model()`. Any `Agent("provider:name")` calls `infer_model` with a string that can come from a parameter, an environment variable
or a recorded file, so no static analysis can say a test never asks for Groq. Counting the tests that name `infer_model`
does not help: the files `conftest.py` always loads call it 13 times and hold 78 `getattr` calls with computed names.

The seven commits in the function-local row share this shape (`infer_model`, `infer_embedding_model`,
`infer_image_generation_model`, a method reached through its base class, `Agent.to_cli`). Dropping those edges would
narrow them to between 2 and 294 tests, and would skip tests that fail. `tests/testing/test_import_traps.py` holds
runnable examples of each shape.
