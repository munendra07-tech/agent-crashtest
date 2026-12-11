"""The bundled PostgreSQL's runtime folder (tester report, GitHub Codespaces, 11 Dec 2026).

pgserver asks platformdirs for a per-user runtime folder when it is imported.
Without XDG_RUNTIME_DIR, platformdirs falls back to `<tmp>/runtime-<uid>`, and
newer releases refuse that folder when other users can write to it. In the tester's
Codespace it already existed with mode 0756, so `crashtest selftest` failed with
"runtime directory /tmp/runtime-1000 has writable mode 0756; set XDG_RUNTIME_DIR
instead". These tests rebuild that state in a temporary folder.
"""

from __future__ import annotations

import importlib.util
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


# Most Linux machines, GitHub's runners among them, have a usable /run/user/<uid>,
# which platformdirs prefers to the temporary folder; a Codespace has none. Without
# this patch the tests below would skip on CI and never exercise the fix (they did,
# on the first version of this change). platformdirs' private method is checked
# for, so a future platformdirs that renames it fails here loudly instead of skipping.
NO_RUN_USER = (
    "import platformdirs.unix as _u\n"
    "assert hasattr(_u._UnixDefaults, '_default_runtime_dir'), 'platformdirs changed'\n"
    "_u._UnixDefaults._default_runtime_dir = lambda self: self._temp_runtime_dir()\n"
)


@pytest.fixture
def codespace_tmp(tmp_path, monkeypatch):
    """A temp folder whose `runtime-<uid>` exists with mode 0756, no XDG_RUNTIME_DIR,
    and no usable /run/user/<uid>: the tester's Codespace."""
    platformdirs = pytest.importorskip("platformdirs")
    unix = pytest.importorskip("platformdirs.unix")
    if not issubclass(platformdirs.PlatformDirs, unix.Unix):
        pytest.skip("this platform does not use XDG runtime folders (macOS uses ~/Library)")
    if importlib.util.find_spec("platformdirs._runtime") is None:
        pytest.skip(f"platformdirs {platformdirs.__version__} predates the runtime-folder check")
    assert hasattr(unix, "_UnixDefaults"), "platformdirs changed"
    assert hasattr(unix._UnixDefaults, "_default_runtime_dir"), "platformdirs changed"
    monkeypatch.setattr(
        unix._UnixDefaults, "_default_runtime_dir", lambda self: self._temp_runtime_dir()
    )
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    # setenv first so monkeypatch records the variable (even if it was unset) and
    # teardown undoes what ensure_runtime_dir writes to os.environ directly.
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/unused")
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    bad = tmp / f"runtime-{os.geteuid()}"
    bad.mkdir()
    bad.chmod(0o756)
    return tmp


def _strict_platformdirs() -> None:
    """platformdirs refuses the 0756 folder. Skip only for a release from before that check."""
    import platformdirs

    if importlib.util.find_spec("platformdirs._runtime") is None:
        pytest.skip(f"platformdirs {platformdirs.__version__} predates the runtime-folder check")
    with pytest.raises(PermissionError, match="set XDG_RUNTIME_DIR"):
        platformdirs.user_runtime_path(local_stack.PGSERVER_RUNTIME_APP)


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
    target.chmod(0o755)
    name.symlink_to(target)
    fresh = local_stack._private_runtime_dir()
    assert fresh != str(name)
    assert _mode(target) == 0o755  # the symlink was not followed
    assert Path(fresh).parent == tmp_path
    assert _mode(Path(fresh)) == 0o700


def test_pgserver_imports_after_the_fix_where_it_failed_before(codespace_tmp):
    """End to end, in fresh interpreters: the tester's error, then the fix."""
    _strict_platformdirs()
    # Not importorskip: importing pgserver here, with the 0756 folder in place, raises
    # PermissionError (which importorskip does not catch). Only the children import it.
    if importlib.util.find_spec("pgserver") is None:
        pytest.skip("pgserver is not installed")
    env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
    env.update(TMPDIR=str(codespace_tmp), TEMP=str(codespace_tmp), TMP=str(codespace_tmp))

    before = subprocess.run(
        [sys.executable, "-c", NO_RUN_USER + "import pgserver"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert before.returncode != 0
    assert "set XDG_RUNTIME_DIR" in before.stderr

    fixed = NO_RUN_USER + (
        "from crashtest.experiment.local_stack import ensure_runtime_dir\n"
        "ensure_runtime_dir()\n"
        "import pgserver\n"
    )
    after = subprocess.run([sys.executable, "-c", fixed], env=env, capture_output=True, text=True)
    assert after.returncode == 0, after.stderr
    # The note names the folder it used, and does not repeat platformdirs' instruction,
    # which would read as if the run still failed.
    assert "crashtest-runtime-" in after.stderr
    assert "set XDG_RUNTIME_DIR" not in after.stderr
