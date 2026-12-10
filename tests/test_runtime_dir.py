"""The bundled PostgreSQL's runtime folder (tester report, GitHub Codespaces, 11 Dec 2026).

pgserver asks platformdirs for a per-user runtime folder when it is imported.
Without XDG_RUNTIME_DIR, platformdirs falls back to `<tmp>/runtime-<uid>`, and
newer releases refuse that folder unless its mode is 0700. In the tester's
Codespace it already existed with mode 0756, so `crashtest selftest` failed with
"runtime directory /tmp/runtime-1000 has writable mode 0756; set XDG_RUNTIME_DIR
instead". These tests rebuild that state in a temporary folder.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from crashtest.experiment import local_stack

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runtime folders are a Unix thing")


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.fixture
def codespace_tmp(tmp_path, monkeypatch):
    """A temp folder whose `runtime-<uid>` exists with mode 0756, and no XDG_RUNTIME_DIR."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    bad = tmp / f"runtime-{os.geteuid()}"
    bad.mkdir()
    bad.chmod(0o756)
    return tmp


def _strict_platformdirs() -> None:
    platformdirs = pytest.importorskip("platformdirs")
    try:
        platformdirs.user_runtime_path(local_stack.PGSERVER_RUNTIME_APP)
    except PermissionError:
        return
    pytest.skip(f"platformdirs {platformdirs.__version__} accepts a 0756 runtime folder")


def test_a_rejected_fallback_folder_is_replaced_by_a_private_one(codespace_tmp):
    _strict_platformdirs()
    import platformdirs

    path = local_stack.ensure_runtime_dir()

    assert path == str(codespace_tmp / f"crashtest-runtime-{os.geteuid()}")
    assert os.environ["XDG_RUNTIME_DIR"] == path
    assert _mode(Path(path)) == 0o700
    runtime = platformdirs.user_runtime_path(local_stack.PGSERVER_RUNTIME_APP)
    assert Path(path) in runtime.parents
    # The folder someone else left behind is not touched.
    assert _mode(codespace_tmp / f"runtime-{os.geteuid()}") == 0o756


def test_nothing_changes_when_the_runtime_folder_is_usable(tmp_path, monkeypatch):
    good = tmp_path / "xdg"
    good.mkdir(mode=0o700)
    good.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(good))

    assert local_stack.ensure_runtime_dir() is None
    assert os.environ["XDG_RUNTIME_DIR"] == str(good)


def test_the_private_folder_is_tightened_or_replaced_when_it_is_not_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    name = tmp_path / f"crashtest-runtime-{os.geteuid()}"

    # Ours but too open: tightened to 0700.
    name.mkdir()
    name.chmod(0o755)
    assert local_stack._private_runtime_dir() == str(name)
    assert _mode(name) == 0o700

    # A symlink (someone could point it anywhere): a fresh folder is used instead.
    name.rmdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    name.symlink_to(target)
    fresh = local_stack._private_runtime_dir()
    assert fresh != str(name)
    assert Path(fresh).parent == tmp_path
    assert _mode(Path(fresh)) == 0o700


def test_pgserver_imports_after_the_fix_where_it_failed_before(codespace_tmp):
    """End to end, in fresh interpreters: the tester's error, then the fix."""
    _strict_platformdirs()
    pytest.importorskip("pgserver")
    env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
    env.update(TMPDIR=str(codespace_tmp), TEMP=str(codespace_tmp), TMP=str(codespace_tmp))

    before = subprocess.run(
        [sys.executable, "-c", "import pgserver"], env=env, capture_output=True, text=True
    )
    assert before.returncode != 0
    assert "set XDG_RUNTIME_DIR" in before.stderr

    fixed = (
        "from crashtest.experiment.local_stack import ensure_runtime_dir\n"
        "ensure_runtime_dir()\n"
        "import pgserver\n"
    )
    after = subprocess.run([sys.executable, "-c", fixed], env=env, capture_output=True, text=True)
    assert after.returncode == 0, after.stderr
    assert "using" in after.stderr  # the note says which folder it used
