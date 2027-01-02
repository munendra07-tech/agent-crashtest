"""A wrong --python path is said before anything is started, and names the option."""

from __future__ import annotations

from crashtest import cli


def test_a_wrong_python_path_is_refused_before_the_stack_starts(monkeypatch, capsys, tmp_path):
    def started(*_a, **_k):
        raise AssertionError("the stack was started")

    monkeypatch.setattr(cli, "_start_stack", started)
    missing = str(tmp_path / "no-such-python")
    code = cli.main(["run", "refunds", "--agent", "stable_key", "--python", missing])
    said = capsys.readouterr().err
    assert code == 2 and "--python" in said and "no-such-python" in said, said
