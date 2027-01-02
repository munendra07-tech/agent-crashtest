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
        "AGENT_TIMEOUT": "60",
    }
    done = subprocess.run(
        [bash, "-e", "run.sh"], cwd=tmp_path, env=env, capture_output=True, timeout=60
    )
    assert done.returncode == 2, done.stderr
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "| `refunds` | (no report) | 2 |" in summary, summary


def _action(tmp_path, agent_timeout: str) -> tuple[subprocess.CompletedProcess[bytes], str]:
    """The run script with a crashtest that only records its arguments."""
    bash = _bash()
    if bash is None:
        pytest.skip("no bash to run the Action's script")
    (tmp_path / "bin").mkdir()
    stub = tmp_path / "bin" / "crashtest"
    stub.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$@" > args.txt\nexit 3\n',
        encoding="utf-8",
        newline="\n",
    )
    stub.chmod(0o755)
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
        "FAIL_ON_DUPLICATE": "false",
        "AGENT_TIMEOUT": agent_timeout,
    }
    done = subprocess.run(
        [bash, "-e", "run.sh"], cwd=tmp_path, env=env, capture_output=True, timeout=60
    )
    args = tmp_path / "args.txt"
    return done, args.read_text(encoding="utf-8") if args.exists() else ""


@pytest.mark.parametrize("seconds", ["60", "180", "2.5"])
def test_the_agent_timeout_is_passed_on(tmp_path, seconds):
    done, args = _action(tmp_path, seconds)
    assert f"--agent-timeout\n{seconds}\n" in args, done.stderr
    assert done.returncode == 3
    assert b"agent-timeout input" in done.stdout  # the INCONCLUSIVE message names it


@pytest.mark.parametrize("value", ["", "0", "0.0", "-5", "abc", "1; touch pwned", "$(touch pwned)"])
def test_an_agent_timeout_that_is_no_positive_number_is_refused(tmp_path, value):
    done, args = _action(tmp_path, value)
    assert done.returncode == 2, done.stderr
    assert b"agent-timeout must be a positive number of seconds" in done.stdout
    said = done.stdout + done.stderr  # not printed: it could hold a workflow command
    assert value in ("", "0", "0.0") or value.encode() not in said
    assert args == "" and not (tmp_path / "pwned").exists()


def test_the_agent_timeout_input_is_never_pasted_into_the_script():
    text = (ROOT / "action.yml").read_text(encoding="utf-8")
    assert "  agent-timeout:\n" in text and 'default: "60"' in text
    assert "AGENT_TIMEOUT: ${{ inputs.agent-timeout }}" in text
    assert "${{" not in _script()


def _run_with_fail_on(value: str, tmp_path) -> tuple[subprocess.CompletedProcess, bool]:
    """The Action's script with a stand-in crashtest that finds a duplicate (exit code 1)."""
    bash = _bash()
    if bash is None:
        pytest.skip("no bash to run the Action's script")
    (tmp_path / "bin").mkdir()
    stub = tmp_path / "bin" / "crashtest"
    stub.write_text("#!/usr/bin/env bash\n: > ran\nexit 1\n", encoding="utf-8", newline="\n")
    stub.chmod(0o755)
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
        "FAIL_ON_DUPLICATE": value,
        "AGENT_TIMEOUT": "60",
    }
    done = subprocess.run(
        [bash, "-e", "run.sh"], cwd=tmp_path, env=env, capture_output=True, timeout=60
    )
    return done, (tmp_path / "ran").exists()


@pytest.mark.parametrize("value", ["true", "True", "TRUE"])
def test_every_spelling_of_true_fails_the_step_on_a_duplicate(value, tmp_path):
    done, ran = _run_with_fail_on(value, tmp_path)
    assert ran and done.returncode == 1, done.stdout + done.stderr
    assert b"::error title=agent-crashtest::duplicate or lost refund" in done.stdout


@pytest.mark.parametrize("value", ["false", "False", "FALSE"])
def test_every_spelling_of_false_warns_and_passes(value, tmp_path):
    done, ran = _run_with_fail_on(value, tmp_path)
    assert ran and done.returncode == 0, done.stdout + done.stderr
    assert b"::warning title=agent-crashtest::duplicate or lost refund" in done.stdout


@pytest.mark.parametrize(
    "value", ["", "yes", "no", "1", "0", "tru", "tRue", " true", "false\n::error::x"]
)
def test_any_other_value_is_refused_before_a_scenario_runs(value, tmp_path):
    """It used to switch the gate off: a duplicate refund gave a warning and a green step."""
    done, ran = _run_with_fail_on(value, tmp_path)
    assert not ran and done.returncode == 2, done.stdout + done.stderr
    assert b"fail-on-duplicate-effect must be true or false" in done.stdout
    assert b"::error::x" not in done.stdout + done.stderr  # the value is not printed


def test_a_fail_beside_an_inconclusive_scenario_is_named_in_the_message(tmp_path):
    """The exit code is 3, and the message used to say only "INCONCLUSIVE: no result"."""
    bash = _bash()
    if bash is None:
        pytest.skip("no bash to run the Action's script")
    (tmp_path / "bin").mkdir()
    stub = tmp_path / "bin" / "crashtest"
    stub.write_text(
        """#!/usr/bin/env bash
if [ "$2" = refunds ]; then r=FAIL; c=1; else r=INCONCLUSIVE; c=3; fi
while [ $# -gt 0 ]; do [ "$1" = --junit-file ] && f="$2"; shift; done
echo "<testsuite><properties><property name='result' value='$r'/></properties></testsuite>" > "$f"
exit $c
""",
        encoding="utf-8",
        newline="\n",
    )
    stub.chmod(0o755)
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
        "SCENARIO": "all",
        "FAIL_ON_DUPLICATE": "true",
        "AGENT_TIMEOUT": "60",
    }
    done = subprocess.run(
        [bash, "-e", "run.sh"], cwd=tmp_path, env=env, capture_output=True, timeout=60
    )
    assert done.returncode == 3, done.stdout + done.stderr
    [message] = [x for x in done.stdout.splitlines() if x.startswith(b"::error")]
    assert b"duplicate or lost refund" in message and b"INCONCLUSIVE" in message, message
