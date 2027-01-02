"""Pure distribution metadata checks shared by the packaging CLI and its unit tests."""

import email.policy
from email.parser import Parser


def check_metadata(raw: bytes, readme: str, version: str, project: str = "pytest-selective") -> None:
    metadata = Parser(policy=email.policy.default).parsestr(raw.decode("utf-8"))
    assert metadata["Name"] == project, "wrong distribution name"
    assert metadata.get_all("Version") == [version], "unexpected distribution version"
    assert metadata["Description-Content-Type"] == "text/markdown", "README must render as Markdown"
    description = metadata.get_payload()
    assert isinstance(description, str), "expected a text description"
    assert description.strip() == readme.strip(), "distribution description differs from README.md"
