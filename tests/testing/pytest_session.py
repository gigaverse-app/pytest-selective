"""Run a real pytest session in a temporary repository."""

import os
import subprocess
import sys
from pathlib import Path


def run_pytest(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """With the installed plugin, the way a consumer's shell does."""
    # Autoload is deliberate: this must exercise distribution entry-point discovery.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"}
    }
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *args], cwd=repo, env=env, capture_output=True, text=True, timeout=60
    )


def run_isolated_pytest(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Without installed plugins or configuration, so only the repository's own files decide the result."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(repo))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rfE", "-c", "", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
