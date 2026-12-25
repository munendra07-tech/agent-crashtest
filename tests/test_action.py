"""The GitHub Action's run script, with a stand-in for crashtest."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _bash() -> str | None:
    if sys.platform != "win32":
        return shutil.which("bash")
    # Not the bash of WSL, which cannot run the script against Windows paths.
    git = shutil.which("git")
    for folder in Path(git).resolve().parents[:3] if git else []:
        if (bash := folder / "bin" / "bash.exe").is_file():
            return str(bash)
    return None


def _script() -> str:
    text = (ROOT / "action.yml").read_text(encoding="utf-8")
    block = text.split("      id: run\n", 1)[1].split("      run: |\n", 1)[1]
    return textwrap.dedent(block)


def test_an_earlier_report_is_not_shown_for_a_run_that_made_none(tmp_path):
    """Exit code 2 beside an old PASS, read from the report an earlier step left."""
    bash = _bash()
    if bash is None:
        pytest.skip("no bash to run the Action's script")
    (tmp_path / "bin").mkdir()
    stub = tmp_path / "bin" / "crashtest"
    stub.write_text("#!/usr/bin/env bash\nexit 2\n", encoding="utf-8", newline="\n")
    stub.chmod(0o755)
    (tmp_path / "crashtest-junit.xml").write_text(
        '<testsuites><properties><property name="result" value="PASS"/></properties></testsuites>',
        encoding="utf-8",
    )
    (tmp_path / "run.sh").write_text(_script(), encoding="utf-8", newline="\n")
    env = {
        **os.environ,
        "PATH": os.pathsep.join(
            [str(tmp_path / "bin"), str(Path(sys.executable).parent), os.environ["PATH"]]
        ),
        "GITHUB_WORKSPACE": ".",
        "RUNNER_TEMP": ".",
        "GITHUB_STEP_SUMMARY": "summary.md",
        "GITHUB_OUTPUT": "output.txt",
        "AGENT": "x",
        "TRIALS": "1",
        "SCENARIO": "refunds",
        "FAIL_ON_DUPLICATE": "true",
    }
    done = subprocess.run(
        [bash, "-e", "run.sh"], cwd=tmp_path, env=env, capture_output=True, timeout=60
    )
    assert done.returncode == 2, done.stderr
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "| `refunds` | (no report) | 2 |" in summary, summary
