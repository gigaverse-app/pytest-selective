"""Repository-scoped Git execution, also usable by the standalone expansion guard."""

import os
import subprocess
import sys
from pathlib import Path

# Hook location variables outrank `git -C`, including in linked worktrees.
# The explicitly requested repository and optional private index must win.
GIT_LOCATION_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_CEILING_DIRECTORIES",
        "GIT_QUARANTINE_PATH",
        "GIT_INDEX_VERSION",
        "GIT_SHALLOW_FILE",
        "GIT_GRAFT_FILE",
    }
)


def git_environment() -> dict[str, str]:
    """Keep authentication/configuration while removing inherited repository locations."""
    return {name: value for name, value in os.environ.items() if name not in GIT_LOCATION_ENV}


def git(repo: Path, *args: str, data: bytes | None = None, index: Path | None = None, lazy_fetch: bool = True) -> bytes:
    """Run against the requested repository, preserving binary blobs and failure details."""
    environment = git_environment()
    if not lazy_fetch:
        environment["GIT_NO_LAZY_FETCH"] = "1"
    if index is not None:
        environment["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=data,
        capture_output=True,
        check=True,
        env=environment,
    ).stdout


def fetch_missing_objects(repo: Path, ids: set[str]) -> None:
    """Amortize promisor transport setup; native lazy fetching remains the fallback."""
    if os.environ.get("GIT_NO_LAZY_FETCH", "0").lower() not in {"0", "false", "no", "off", ""}:
        return
    try:
        remotes = git(repo, "config", "--null", "--type=bool", "--get-regexp", r"^remote\..*\.promisor$")
    except subprocess.CalledProcessError:
        return
    for entry in remotes.split(b"\0"):
        key, _, value = entry.partition(b"\n")
        if value != b"true":
            continue
        remote = key.decode()[len("remote.") : -len(".promisor")]
        try:
            git(
                repo,
                "-c",
                "fetch.negotiationAlgorithm=noop",
                "fetch",
                remote,
                "--no-tags",
                "--no-write-fetch-head",
                "--recurse-submodules=no",
                "--filter=blob:none",
                "--no-auto-gc",
                "--stdin",
                data=("\n".join(sorted(ids)) + "\n").encode(),
            )
        except subprocess.CalledProcessError:
            continue
        return


def git_text(repo: Path, *args: str, index: Path | None = None) -> str:
    """UTF-8 text with universal newlines, independent of the Windows locale."""
    return git(repo, *args, index=index).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def pull_request_merge_base(repo: Path, base: str, head: str, pr_head: str) -> str:
    """
    The base a pull request's merge commit was built on, or `base` when that is not provable.

    GitHub checks out `refs/pull/N/merge`: the PR head merged into the base branch's current tip.
    The event's `pull_request.base.sha` can be older, so commits that landed on the base branch
    since would read as the PR's own changes: a release's version bump then selects every test.
    When `head` is that merge (two parents, the second the PR head) and `base` is an ancestor of
    the first parent, the first parent is the tested base. A push, a shallow history or any other
    shape keeps `base`, which is never narrower than the truth.
    """
    if not pr_head:
        return base
    try:
        parents = git_text(repo, "rev-list", "--parents", "-n", "1", head).split()[1:]
        if len(parents) != 2 or parents[1] != git_text(repo, "rev-parse", f"{pr_head}^{{commit}}").strip():
            return base
        git(repo, "merge-base", "--is-ancestor", base, parents[0])
    except subprocess.CalledProcessError:
        return base
    return parents[0]


def tested_base(repo: Path, base: str, head: str, pr_head: str, action: str) -> str:
    """`pull_request_merge_base`, saying on stderr when it replaces the event's base."""
    tested = pull_request_merge_base(repo, base, head, pr_head)
    if tested != base:
        print(
            f"{action} against the tested merge's base {tested}; the event's base {base} is behind it.",
            file=sys.stderr,
        )
    return tested
