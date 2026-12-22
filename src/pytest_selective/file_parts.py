"""Divide one test file between pytest sessions by the cases pytest collects.

A plan names a part (`tests/test_x.py=2/4`), never the cases in it. Each session collects the whole
file and keeps its own share, so a case no plan has seen still belongs to exactly one part.

Loaded with the pytest plugin in every session: keep this module stdlib-only.
"""

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass

PART_OPTION = "--selective-part"
#: The JUnit suite property naming each part a report covers, as `str(FilePart)`.
PART_PROPERTY = "pytest-selective.part"


@dataclass(frozen=True)
class FilePart:
    """Part `index` of `count` (from 1) of the test file at `path`."""

    path: str
    index: int
    count: int

    def __post_init__(self) -> None:
        if not 1 <= self.index <= self.count:
            raise ValueError(f"{self} is not between 1/{self.count} and {self.count}/{self.count}")

    @classmethod
    def parse(cls, value: str) -> "FilePart":
        path, separator, fraction = value.rpartition("=")
        index, slash, count = fraction.partition("/")
        if not (path and separator and slash and index.isdecimal() and count.isdecimal()):
            raise ValueError(f"{value!r} is not FILE=INDEX/COUNT, such as tests/test_x.py=2/4")
        return cls(path=path, index=int(index), count=int(count))

    def __str__(self) -> str:
        return f"{self.path}={self.index}/{self.count}"

    @property
    def argument(self) -> str:
        """The pytest argument that runs this part."""
        return f"{PART_OPTION}={self}"


@dataclass(frozen=True)
class CollectedPart:
    """What one session did with its part. All parts of a file must report the same `total` and `digest`."""

    part: FilePart
    #: Cases this session kept, and the cases of the whole file (after `-k`, `-m` and the like).
    kept: int
    total: int
    #: Identifies the whole file's cases, so sessions that collected different cases can be told apart.
    digest: str


def partition(case_ids: Iterable[str], count: int) -> dict[str, int]:
    """Assign every case ID to one part, from 1 to `count`.

    The answer depends only on the set of IDs. Collection order may differ between sessions (a
    random-order plugin, a parameter list built from a set), and recorded durations may be missing or
    stale, so neither decides which part runs a case. Neighbours go to different parts because
    parametrized cases of one test tend to cost the same.
    """
    return {case_id: position % count + 1 for position, case_id in enumerate(sorted(set(case_ids)))}


def digest(case_ids: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(set(case_ids))).encode("utf-8", "surrogatepass")).hexdigest()
