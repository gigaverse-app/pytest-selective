"""Distribution descriptions preserve real Markdown, including UTF-8 text."""

import pytest

from scripts.distribution_metadata import check_metadata


def test_utf8_description_round_trips() -> None:
    readme = "# Tests\n\nREADME → wheel · sdist\n"
    raw = f"Name: pytest-selective\nVersion: 1.0.0\nDescription-Content-Type: text/markdown\n\n{readme}".encode()
    check_metadata(raw, readme, version="1.0.0")


def test_stale_description_fails() -> None:
    raw = b"Name: pytest-selective\nVersion: 1.0.0\nDescription-Content-Type: text/markdown\n\nOld README\n"
    with pytest.raises(AssertionError, match="description differs"):
        check_metadata(raw, "Current README", version="1.0.0")


def test_stale_distribution_version_fails() -> None:
    raw = b"Name: pytest-selective\nVersion: 1.11.1\nDescription-Content-Type: text/markdown\n\nREADME\n"
    with pytest.raises(AssertionError, match="version"):
        check_metadata(raw, "README", version="1.11.2")
