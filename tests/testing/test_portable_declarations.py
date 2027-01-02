"""Non-Python adapters use declarations without importing the selection engine."""

import subprocess
import sys


def test_portable_api_has_no_pytest_or_selection_imports():
    code = r"""
import sys
from selective_deps import dependency_edges, contents_node
files = {'web/read.ts', 'web/read.ts.gv-dependency.yaml', 'fixtures/data.json'}
manifests = {'web/read.ts.gv-dependency.yaml': b'dependencies:\n  - inputs: ["//fixtures/*.json"]\n    kind: content\n'}
edges = dependency_edges(manifests, files, revision='example')
assert edges == {'web/read.ts': {'web/read.ts.gv-dependency.yaml', contents_node('fixtures/data.json')}}
assert not any(name == 'pytest' or name.startswith(('pytest.', '_pytest', 'pytest_selective.')) for name in sys.modules)
"""
    result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_reviewed_readers_without_inputs_depend_only_on_their_manifest():
    from selective_deps import dependency_edges

    files = {"ci/.gv-dependencies.yaml", "ci/report.mjs", "ci/upload.mjs"}
    manifest = b'dependencies:\n  - readers: ["*.mjs"]\n    inputs: []\n    reason: Reads only generated reports.\n'
    edges = dependency_edges({"ci/.gv-dependencies.yaml": manifest}, files)
    assert edges == {"ci/report.mjs": {"ci/.gv-dependencies.yaml"}, "ci/upload.mjs": {"ci/.gv-dependencies.yaml"}}


def test_a_rule_without_inputs_must_say_why():
    import pytest
    from selective_deps import DependencyDeclarationError, dependency_edges

    files = {"ci/.gv-dependencies.yaml", "ci/report.mjs"}
    manifest = b'dependencies:\n  - readers: ["report.mjs"]\n    inputs: []\n'
    with pytest.raises(DependencyDeclarationError, match="requires a reason"):
        dependency_edges({"ci/.gv-dependencies.yaml": manifest}, files)


def test_stem_pairs_each_reader_with_its_own_sibling():
    from selective_deps import dependency_edges

    files = {"ci/.gv-dependencies.yaml", "ci/a.mjs", "ci/a.test.mjs", "ci/b.mjs", "ci/b.test.mjs"}
    manifest = b'dependencies:\n  - readers: ["*.test.mjs"]\n    inputs: ["{stem}.mjs"]\n'
    edges = dependency_edges({"ci/.gv-dependencies.yaml": manifest}, files)
    assert edges["ci/a.test.mjs"] == {"ci/.gv-dependencies.yaml", "ci/a.mjs"}
    assert edges["ci/b.test.mjs"] == {"ci/.gv-dependencies.yaml", "ci/b.mjs"}


def test_stem_reports_the_reader_whose_sibling_is_missing():
    import pytest
    from selective_deps import DependencyDeclarationError, dependency_edges

    files = {"ci/.gv-dependencies.yaml", "ci/a.mjs", "ci/a.test.mjs", "ci/b.test.mjs"}
    manifest = b'dependencies:\n  - readers: ["*.test.mjs"]\n    inputs: ["{stem}.mjs"]\n'
    with pytest.raises(DependencyDeclarationError, match=r"reader ci/b\.test\.mjs.*'b\.mjs' matches no tracked files"):
        dependency_edges({"ci/.gv-dependencies.yaml": manifest}, files)


def test_other_brace_placeholders_remain_invalid():
    import pytest
    from selective_deps import DependencyDeclarationError, dependency_edges

    files = {"ci/.gv-dependencies.yaml", "ci/a.mjs", "ci/a.test.mjs"}
    manifest = b'dependencies:\n  - readers: ["*.test.mjs"]\n    inputs: ["{name}.mjs"]\n'
    with pytest.raises(DependencyDeclarationError, match="invalid repository-relative dependency pattern"):
        dependency_edges({"ci/.gv-dependencies.yaml": manifest}, files)


def test_a_rule_without_inputs_rejects_a_kind():
    import pytest
    from selective_deps import DependencyDeclarationError, dependency_edges

    files = {"ci/.gv-dependencies.yaml", "ci/report.mjs"}
    manifest = b"dependencies: [{readers: [report.mjs], inputs: [], kind: import, reason: Reviewed.}]"
    with pytest.raises(DependencyDeclarationError, match="follows nothing"):
        dependency_edges({"ci/.gv-dependencies.yaml": manifest}, files)


def test_is_declaration_matches_pure_posix_path_semantics():
    from pathlib import PurePosixPath

    from selective_deps import DIRECTORY_MANIFEST, SIDECAR_SUFFIX, is_declaration

    cases = [
        "",
        ".",
        "..",
        "/",
        DIRECTORY_MANIFEST,
        f"/{DIRECTORY_MANIFEST}",
        f"./{DIRECTORY_MANIFEST}",
        f"a/{DIRECTORY_MANIFEST}",
        f"a/b/{DIRECTORY_MANIFEST}",
        f"a//{DIRECTORY_MANIFEST}",
        f"{DIRECTORY_MANIFEST}/",
        f"a/{DIRECTORY_MANIFEST}/",
        f"a/{DIRECTORY_MANIFEST}/.",
        f"a/{DIRECTORY_MANIFEST}/./",
        f"a/{DIRECTORY_MANIFEST}/..",
        f"a/{DIRECTORY_MANIFEST}/child.py",
        f"a\\{DIRECTORY_MANIFEST}",
        f"foo{DIRECTORY_MANIFEST}",
        f"a/foo{DIRECTORY_MANIFEST}",
        f"a/{DIRECTORY_MANIFEST}.bak",
        SIDECAR_SUFFIX,
        f"a/reader.py{SIDECAR_SUFFIX}",
        f"a\\reader.py{SIDECAR_SUFFIX}",
        f"a/reader.py{SIDECAR_SUFFIX}/",
        f"a/{DIRECTORY_MANIFEST}{SIDECAR_SUFFIX}",
        "src/app.py",
    ]
    for path in cases:
        expected = path.endswith(SIDECAR_SUFFIX) or PurePosixPath(path).name == DIRECTORY_MANIFEST
        assert is_declaration(path) is expected, f"mismatch for {path!r}"


def test_bisect_prefix_narrowing_matches_full_scan_across_glob_edge_cases():
    import pytest
    from selective_deps import DependencyDeclarationError, match_inputs
    from selective_deps.parser import _FileInventory, _match_inputs, _path_pattern

    files = {
        ".env",
        ".hidden/a.txt",
        "A.py",
        "a.py",
        "a/b.py",
        "a/.dot",
        "a/b/c.py",
        "a/b/d.py",
        "a/b/x/y/c.py",
        "a+b/file(1).txt",
        "a$b/c^d.txt",
        "ab/c.py",
        "é/café.txt",
        "z/\U0010ffff/leaf.txt",
        "\U0010ffff/root.txt",
    }
    inv = _FileInventory(files)
    valid_queries = [
        ("a.py", "."),
        ("A.py", "."),
        ("*.py", "."),
        ("?.py", "."),
        ("**", "."),
        ("**/*.py", "."),
        ("a/**", "."),
        ("a/*", "."),
        ("a/**/c.py", "."),
        ("**", "a"),
        ("*", "a"),
        ("**/c.py", "a"),
        (".dot", "a"),
        (".*", "a"),
        (".*", "."),
        (".hidden/*", "."),
        ("a+b/file(1).txt", "."),
        ("a+b/file(?).txt", "."),
        ("a$b/c^*.txt", "."),
        ("é/*", "."),
        ("z/\U0010ffff/*", "."),
        ("z/\U0010ffff/**", "."),
        ("\U0010ffff/*", "."),
        ("\U0010ffff/**", "."),
    ]
    for pattern, directory in valid_queries:
        rooted = pattern if directory == "." else f"{directory}/{pattern}"
        oracle = {path for path in files if _path_pattern(rooted).fullmatch(path)}
        assert oracle, f"test query {pattern!r} in {directory!r} should match at least one fixture file"
        assert _match_inputs(pattern, inv, "loc", directory) == oracle
        assert match_inputs(pattern, files, "loc", directory) == oracle

    invalid_patterns = [
        "",
        "./a.py",
        "../a.py",
        "a//b.py",
        "/a.py",
        "a/",
        "a[bc].py",
        "a\\b.py",
        "a:b.py",
        "a/{name}.py",
        "a**b.py",
        "a/**b/c.py",
    ]
    for bad in invalid_patterns:
        with pytest.raises(DependencyDeclarationError, match="invalid repository-relative dependency pattern"):
            _match_inputs(bad, inv, "loc", ".")
        with pytest.raises(DependencyDeclarationError, match="invalid repository-relative dependency pattern"):
            match_inputs(bad, files, "loc", ".")

    for missing, directory in [("nope.py", "."), ("nope/*", "."), ("a/nope/**", "."), ("*.rs", "a")]:
        with pytest.raises(DependencyDeclarationError, match="matches no tracked files"):
            _match_inputs(missing, inv, "loc", directory)
        with pytest.raises(DependencyDeclarationError, match="matches no tracked files"):
            match_inputs(missing, files, "loc", directory)


def test_dependency_edges_cache_isolates_callers_and_preserves_error_revisions():
    import pytest
    from selective_deps import DependencyDeclarationError, contents_node, dependency_edges

    files = {
        "a/.gv-dependencies.yaml",
        "a/read.py",
        "a/data.json",
        "b/tool.py",
        "b/tool.py.gv-dependency.yaml",
    }
    manifests = {
        "a/.gv-dependencies.yaml": (
            b'dependencies:\n  - readers: ["*.py"]\n    inputs: ["data.json"]\n    kind: content\n'
        ),
        "b/tool.py.gv-dependency.yaml": b'dependencies:\n  - inputs: ["//a/data.json"]\n',
    }
    first = dependency_edges(manifests, files, revision="rev-1")
    first["a/read.py"].add("mutated/should-not-leak.py")
    first["injected.py"] = {"x"}

    second = dependency_edges(manifests, files, revision="rev-2")
    assert second == {
        "a/read.py": {"a/.gv-dependencies.yaml", contents_node("a/data.json")},
        "b/tool.py": {"b/tool.py.gv-dependency.yaml", "a/data.json"},
    }

    bad_manifests = {**manifests, "b/tool.py.gv-dependency.yaml": b'dependencies:\n  - inputs: ["missing.json"]\n'}
    with pytest.raises(DependencyDeclarationError, match="rev-error-1:b/tool.py.gv-dependency.yaml"):
        dependency_edges(bad_manifests, files, revision="rev-error-1")
    with pytest.raises(DependencyDeclarationError, match="rev-error-2:b/tool.py.gv-dependency.yaml"):
        dependency_edges(bad_manifests, files, revision="rev-error-2")


def test_parse_manifest_matches_between_csafeloader_and_safeloader(monkeypatch):
    import pytest
    import yaml
    from selective_deps import DependencyDeclarationError, parse_manifest
    from selective_deps import parser as parser_mod

    loaders = [yaml.SafeLoader]
    if hasattr(yaml, "CSafeLoader"):
        loaders.append(yaml.CSafeLoader)

    valid_cases = [
        b"dependencies: []\n",
        b'\xef\xbb\xbfdependencies:\n  - inputs: ["a.json"]\n    kind: content\n    reason: "yes"\n',
    ]
    for source in valid_cases:
        results = []
        for loader in loaders:
            monkeypatch.setattr(parser_mod, "_YAML_LOADER", loader)
            results.append(parse_manifest(source, "tree:m.yaml"))
        assert all(result == results[0] for result in results)

    invalid_cases = [
        (b"", "tree:m.yaml"),
        (b"dependencies:\n  - &r\n    inputs: [a]\n  - *r\n", "YAML aliases are not supported"),
        (b"dependencies: []\ndependencies: []\n", "duplicate or non-string YAML key"),
        (b"1: []\n", "duplicate or non-string YAML key"),
        (b"yes: []\n", "duplicate or non-string YAML key"),
        (b"dependencies:\n  - inputs: [a]\n    <<: {reason: hi}\n", "duplicate or non-string YAML key"),
        (b"---\ndependencies: []\n---\ndependencies: []\n", "tree:m.yaml"),
        (b"dependencies: [unclosed\n", "tree:m.yaml"),
    ]
    for source, pattern in invalid_cases:
        for loader in loaders:
            monkeypatch.setattr(parser_mod, "_YAML_LOADER", loader)
            with pytest.raises(DependencyDeclarationError, match=pattern):
                parse_manifest(source, "tree:m.yaml")


def test_dependency_edges_randomized_equivalence_with_linear_glob_scan():
    import random

    import yaml
    from selective_deps import DependencyDeclarationError, dependency_edges
    from selective_deps.parser import _FileInventory, _match_inputs, _path_pattern

    rnd = random.Random(2027)
    dirs = ["a", "b", "a/b", "c.d", "a/b/é"]
    names = ["x.py", "y.py", "xy.rs", "é.txt", ".hid", "run.test.mjs", "run.json", "z"]

    def mutate(path: str) -> str:
        segments = path.split("/")
        roll = rnd.random()
        if roll < 0.25:
            return path
        if roll < 0.45:
            segments[-1] = "*" + segments[-1][1:] if len(segments[-1]) > 1 else "*"
        elif roll < 0.60:
            segments[-1] = segments[-1][:-1] + "?"
        elif roll < 0.80:
            cut = rnd.randrange(len(segments))
            segments = segments[:cut] + ["**"] + ([segments[-1]] if rnd.random() < 0.5 else [])
        else:
            segments = ["**"] + segments[rnd.randrange(len(segments)) :]
        return "/".join(segments)

    for _ in range(250):
        files = {f"{rnd.choice(dirs)}/{rnd.choice(names)}" for _ in range(rnd.randint(4, 20))}
        directory = rnd.choice(["", "a/"])
        manifest_path = f"{directory}.gv-dependencies.yaml"
        inventory = _FileInventory(files | {manifest_path})
        sample_files = sorted(files)

        def make_pattern() -> str:
            chosen = rnd.choice(sample_files)
            if chosen.startswith(directory) and rnd.random() < 0.7:
                return mutate(chosen[len(directory) :])
            return "//" + mutate(chosen)

        rules = []
        for _ in range(rnd.randint(1, 2)):
            patterns = [make_pattern() for _ in range(rnd.randint(1, 2))]
            for pat in patterns:
                raw = pat[2:] if pat.startswith("//") else pat
                base_dir = "." if pat.startswith("//") else (directory.rstrip("/") or ".")
                rooted = raw if base_dir == "." else f"{base_dir}/{raw}"
                expected = {p for p in inventory.files if _path_pattern(rooted).fullmatch(p)}
                try:
                    actual = _match_inputs(raw, inventory, "r", base_dir)
                except DependencyDeclarationError:
                    assert not expected
                else:
                    assert actual == expected
            rules.append(
                {
                    "readers": [make_pattern()],
                    "inputs": patterns,
                    "kind": rnd.choice(["content", "import"]),
                    "reason": "fuzz",
                }
            )
        source = yaml.safe_dump({"dependencies": rules}, allow_unicode=True).encode()
        try:
            edges = dependency_edges({manifest_path: source}, inventory.files, revision="fuzz")
        except DependencyDeclarationError:
            continue
        assert all(manifest_path in deps for deps in edges.values())
