"""Run a real pytest session with the installed plugin, the way a consumer's shell does."""

import os
import subprocess
import sys
from pathlib import Path


def run_pytest(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # Autoload is deliberate: this must exercise distribution entry-point discovery.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"}
    }
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *args], cwd=repo, env=env, capture_output=True, text=True, timeout=60
    )
