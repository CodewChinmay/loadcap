
"""Run the VS Code extension's own tests through pytest."""

import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
EXTENSION_DIR = ROOT / "packaging" / "integrations" / "vscode"


def test_vscode_extension():
    node = shutil.which("node")

    if node is None:
        pytest.skip("Node.js is not installed")

    version = subprocess.run(
        [node, "--version"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    major = int(version.lstrip("v").split(".", 1)[0])

    if major < 20:
        pytest.skip(f"Node.js 20 or newer is required; found {version}")

    result = subprocess.run(
        [node, "--test", "test.js"],
        cwd=EXTENSION_DIR,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, (
        f"VS Code extension tests failed:\n"
        f"{result.stdout}\n"
        f"{result.stderr}"
    )
