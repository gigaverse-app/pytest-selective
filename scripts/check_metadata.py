"""Prove both release archives contain the current package README as their description."""
# gv:test-dependency: scripts/distribution_metadata.py

import tarfile
import tomllib
import zipfile
from pathlib import Path

from distribution_metadata import check_metadata

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    for project, folder in (("pytest-selective", ROOT), ("selective-deps", ROOT / "declarations")):
        assert tomllib.loads((folder / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] == version
        readme = (folder / "README.md").read_text(encoding="utf-8")
        stem = project.replace("-", "_")
        wheels = list((ROOT / "dist").glob(f"{stem}-*.whl"))
        sdists = list((ROOT / "dist").glob(f"{stem}-*.tar.gz"))
        assert len(wheels) == len(sdists) == 1, f"expected one wheel and one sdist for {project}"
        with zipfile.ZipFile(wheels[0]) as wheel:
            metadata = [name for name in wheel.namelist() if name.endswith(".dist-info/METADATA")]
            assert len(metadata) == 1
            check_metadata(wheel.read(metadata[0]), readme, version, project)
        with tarfile.open(sdists[0]) as sdist:
            metadata = [member for member in sdist if member.name.endswith("/PKG-INFO") and member.name.count("/") == 1]
            assert len(metadata) == 1
            stream = sdist.extractfile(metadata[0])
            assert stream is not None
            check_metadata(stream.read(), readme, version, project)
        print(f"{project}: wheel and sdist contain the current Markdown README")


if __name__ == "__main__":
    main()
