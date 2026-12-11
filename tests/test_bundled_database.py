"""Where the bundled PostgreSQL (pgserver) exists, and the message where it doesn't.

pgserver 0.1.4 ships wheels only, for Python 3.12 (with our requires-python) on x86_64
Linux, macOS and 64-bit Windows. A tester on another Python got pip's
ResolutionImpossible from `pip install "agent-crashtest[local]"` (12 Dec 2026); the
extras now carry an environment marker, and crashtest explains the alternative.
"""

from __future__ import annotations

import builtins
import itertools
import tomllib
from pathlib import Path

import pytest
from packaging.markers import Marker
from packaging.requirements import Requirement

from crashtest.experiment import local_stack as ls

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def _pgserver_requirements() -> dict[str, Requirement]:
    extras = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"][
        "optional-dependencies"
    ]
    found = {}
    for extra in ("local", "dev"):
        reqs = [Requirement(r) for r in extras[extra]]
        found[extra] = next(r for r in reqs if r.name == "pgserver")
    return found


PYTHONS = [(3, 12), (3, 13), (3, 14)]
PLATFORMS = {
    "linux": ["x86_64", "aarch64", "armv7l"],
    "darwin": ["x86_64", "arm64"],
    "win32": ["AMD64", "ARM64", "x86"],
}


@pytest.mark.parametrize("extra", ["local", "dev"])
def test_the_extras_marker_matches_where_pgserver_has_a_wheel(extra):
    marker: Marker | None = _pgserver_requirements()[extra].marker
    assert marker is not None, f"the {extra} extra installs pgserver everywhere"
    grid = itertools.product(PYTHONS, PLATFORMS.items(), ["CPython", "PyPy"])
    for (major, minor), (plat, machines), impl in grid:
        for machine in machines:
            env = {
                "python_version": f"{major}.{minor}",
                "sys_platform": plat,
                "platform_machine": machine,
                "platform_python_implementation": impl,
            }
            expected = ls.pgserver_has_wheel((major, minor), plat, machine, implementation=impl)
            assert marker.evaluate(env) is expected, env


def test_pgserver_has_wheels_where_pypi_lists_them():
    assert ls.pgserver_has_wheel((3, 12), "linux", "x86_64")
    assert ls.pgserver_has_wheel((3, 12), "darwin", "arm64")
    assert ls.pgserver_has_wheel((3, 12), "win32", "AMD64")
    assert not ls.pgserver_has_wheel((3, 13), "linux", "x86_64")
    assert not ls.pgserver_has_wheel((3, 12), "linux", "aarch64")
    assert not ls.pgserver_has_wheel((3, 12), "win32", "ARM64")
    # manylinux wheels need glibc: Alpine (musl) has none.
    assert not ls.pgserver_has_wheel((3, 12), "linux", "x86_64", libc="")


def _hide_pgserver(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "pgserver" or name.startswith("pgserver."):
            raise ModuleNotFoundError("No module named 'pgserver'", name="pgserver")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    real_find_spec = ls.importlib.util.find_spec
    monkeypatch.setattr(
        ls.importlib.util,
        "find_spec",
        lambda name, *a: None if name == "pgserver" else real_find_spec(name, *a),
    )


def _pretend(monkeypatch, python, sys_platform, system, machine, libc, impl="CPython", cpu=None):
    facts = (python, sys_platform, system, machine, libc, impl, cpu or machine)
    monkeypatch.setattr(ls, "_this_machine", lambda: facts)


def test_32_bit_windows_python_and_pypy_are_told_what_they_need(monkeypatch):
    _hide_pgserver(monkeypatch)
    _pretend(monkeypatch, (3, 12), "win32", "Windows", "x86", "")
    with pytest.raises(ls.BundledDatabaseUnavailable) as err:
        ls.import_pgserver()
    assert "Python 3.12 on Windows x86" in str(err.value)
    assert "64-bit CPython 3.12" in str(err.value)
    _pretend(monkeypatch, (3, 12), "linux", "Linux", "x86_64", "glibc", "PyPy")
    with pytest.raises(ls.BundledDatabaseUnavailable) as err:
        ls.import_pgserver()
    assert "no bundled PostgreSQL for PyPy 3.12" in str(err.value)


@pytest.mark.parametrize(
    ("sys_platform", "build", "cpu", "maxsize", "machine"),
    [
        ("win32", "win32", "AMD64", 2**31 - 1, "x86"),  # 32-bit Python on x64 Windows
        ("win32", "win-amd64", "ARM64", 2**63 - 1, "AMD64"),  # x64 Python on Windows on ARM
        ("linux", "linux-x86_64", "x86_64", 2**31 - 1, "i686"),  # 32-bit userland
        ("linux", "linux-x86_64", "x86_64", 2**63 - 1, "x86_64"),
    ],
)
def test_this_machine_reports_the_interpreter_not_the_cpu(
    monkeypatch, sys_platform, build, cpu, maxsize, machine
):
    monkeypatch.setattr(ls.sys, "platform", sys_platform)
    monkeypatch.setattr(ls.sys, "maxsize", maxsize)
    monkeypatch.setattr(ls.sysconfig, "get_platform", lambda: build)
    monkeypatch.setattr(ls.platform, "machine", lambda: cpu)
    monkeypatch.setattr(ls.platform, "libc_ver", lambda: ("glibc", "2.39"))
    facts = ls._this_machine()
    assert facts[3] == machine and facts[6] == cpu


def test_x64_python_on_windows_on_arm_is_told_to_install_pgserver_by_hand(monkeypatch):
    _hide_pgserver(monkeypatch)
    _pretend(monkeypatch, (3, 12), "win32", "Windows", "AMD64", "", cpu="ARM64")
    with pytest.raises(ls.BundledDatabaseUnavailable) as err:
        ls.import_pgserver()
    msg = str(err.value)
    assert "sees a ARM64 machine" in msg and "pip install pgserver" in msg
    assert 'agent-crashtest[local]"' not in msg


def test_a_missing_pgserver_never_touches_the_runtime_folder(monkeypatch):
    _hide_pgserver(monkeypatch)
    called = []
    monkeypatch.setattr(ls, "ensure_runtime_dir", lambda: called.append(1))
    with pytest.raises(ls.BundledDatabaseUnavailable):
        ls.import_pgserver()
    assert called == []


def test_a_broken_pgserver_says_so_instead_of_not_installed(monkeypatch):
    real_import = builtins.__import__

    def broken(name, *args, **kwargs):
        if name == "pgserver":
            raise ImportError("DLL load failed while importing _psutil_windows", name="psutil")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(ls.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(ls, "ensure_runtime_dir", lambda: None)
    monkeypatch.setattr(builtins, "__import__", broken)
    with pytest.raises(ls.BundledDatabaseUnavailable) as err:
        ls.import_pgserver()
    assert "installed but could not be imported" in str(err.value)
    assert "_psutil_windows" in str(err.value)


def test_serve_with_an_unusable_database_url_exits_2(monkeypatch, tmp_path, capsys):
    from crashtest import cli

    monkeypatch.chdir(tmp_path)
    url = "postgresql://u:p@127.0.0.1:1/x"
    assert cli.main(["serve", "--database-url", url]) == 2
    assert "the local stack did not start" in capsys.readouterr().err


def test_alpine_is_told_it_has_no_glibc(monkeypatch):
    _hide_pgserver(monkeypatch)
    _pretend(monkeypatch, (3, 12), "linux", "Linux", "x86_64", "")
    with pytest.raises(ls.BundledDatabaseUnavailable) as err:
        ls.import_pgserver()
    assert "Linux x86_64 (no glibc)" in str(err.value)


def test_a_python_without_a_wheel_is_told_to_use_3_12_or_database_url(monkeypatch):
    _hide_pgserver(monkeypatch)
    _pretend(monkeypatch, (3, 13), "linux", "Linux", "x86_64", "glibc")
    with pytest.raises(ls.BundledDatabaseUnavailable) as err:
        ls.import_pgserver()
    msg = str(err.value)
    assert "no bundled PostgreSQL for Python 3.13 on Linux x86_64" in msg
    assert "Python 3.12" in msg and "--database-url" in msg


def test_a_supported_python_without_the_extra_is_told_to_install_it(monkeypatch):
    _hide_pgserver(monkeypatch)
    _pretend(monkeypatch, (3, 12), "win32", "Windows", "AMD64", "")
    with pytest.raises(ls.BundledDatabaseUnavailable) as err:
        ls.import_pgserver()
    msg = str(err.value)
    assert 'pip install "agent-crashtest[local]"' in msg
    assert "--database-url" in msg


def test_serve_and_selftest_exit_2_with_the_message(monkeypatch, tmp_path, capsys):
    from crashtest import cli

    _hide_pgserver(monkeypatch)
    _pretend(monkeypatch, (3, 14), "linux", "Linux", "x86_64", "glibc")
    monkeypatch.delenv("CRASHTEST_DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["serve"]) == 2
    assert "no bundled PostgreSQL for Python 3.14" in capsys.readouterr().err
    assert cli.main(["selftest", "--trials", "1"]) == 2
    out = capsys.readouterr()
    assert "no bundled PostgreSQL for Python 3.14" in out.out + out.err
