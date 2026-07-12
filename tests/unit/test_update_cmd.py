"""Unit tests for ``remory update`` (``commands/update_cmd.py``).

The three code paths are isolated by monkeypatching the environment
probes: ``_dev_checkout_root`` (source-checkout detection),
``shutil.which`` (pipx presence), and ``subprocess.run`` (the upgrade
itself). No real pipx invocation happens.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from remory.commands import update_cmd


class _FakeProc:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode


def _no_dev_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update_cmd, "_dev_checkout_root", lambda: None)


def test_run_update_in_dev_checkout_points_at_git_pull_without_calling_pipx(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = Path("/home/dev/remory")
    monkeypatch.setattr(update_cmd, "_dev_checkout_root", lambda: root)

    def _boom(*_args: Any, **_kwargs: Any) -> _FakeProc:
        raise AssertionError("subprocess.run must not be called in a dev checkout")

    monkeypatch.setattr(update_cmd.subprocess, "run", _boom)

    code = update_cmd.run_update()

    assert code == 0
    out = capsys.readouterr().out
    assert "development checkout" in out
    assert f"git -C {root} pull" in out


def test_run_update_without_pipx_prints_adopt_guidance_and_returns_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_dev_checkout(monkeypatch)
    monkeypatch.setattr(update_cmd.shutil, "which", lambda _name: None)

    def _boom(*_args: Any, **_kwargs: Any) -> _FakeProc:
        raise AssertionError("subprocess.run must not be called when pipx is absent")

    monkeypatch.setattr(update_cmd.subprocess, "run", _boom)

    code = update_cmd.run_update()

    assert code == 0
    out = capsys.readouterr().out
    assert "Couldn't find pipx" in out
    assert "pipx install git+https://github.com/jlinnenkamp/remory.git" in out


def test_run_update_with_pipx_success_runs_upgrade_and_returns_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_dev_checkout(monkeypatch)
    monkeypatch.setattr(update_cmd.shutil, "which", lambda _name: "/usr/bin/pipx")

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _FakeProc:
        calls.append(cmd)
        return _FakeProc(0)

    monkeypatch.setattr(update_cmd.subprocess, "run", _fake_run)

    code = update_cmd.run_update()

    assert code == 0
    assert calls == [["pipx", "upgrade", "remory"]]
    out = capsys.readouterr().out
    assert "Updating remory via pipx" in out
    assert "Done. Run 'remory --version' to confirm." in out


def test_run_update_with_pipx_failure_propagates_returncode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_dev_checkout(monkeypatch)
    monkeypatch.setattr(update_cmd.shutil, "which", lambda _name: "/usr/bin/pipx")
    monkeypatch.setattr(update_cmd.subprocess, "run", lambda *_a, **_k: _FakeProc(3))

    code = update_cmd.run_update()

    assert code == 3
    err = capsys.readouterr().err
    assert "pipx upgrade exited with code 3" in err
