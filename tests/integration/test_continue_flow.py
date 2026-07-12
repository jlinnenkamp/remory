"""Integration test for ``remory continue`` against the fake claude binary.

Two topics with differing ``last_chat`` are created; ``remory continue``
(no arg) must resume the more-recently-active one. Resumption is observed
via the fake binary: the resumed topic gains a captured raw entry (its
pending counter ticks up), the other does not, and the recorded argv
contains ``--resume``.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from remory.locking import topic_lock
from remory.raw import RawStatus, list_raw
from remory.topic import read_meta, write_meta

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only fake binary")


@pytest.fixture
def isolated_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    monkeypatch.setenv("REMORY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("REMORY_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("REMORY_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("REMORY_CONFIG_FILE", raising=False)
    yield tmp_path


def _set_last_chat(topic_dir: Path, when: datetime) -> None:
    meta = read_meta(topic_dir)
    with topic_lock(topic_dir):
        write_meta(topic_dir, meta.model_copy(update={"last_chat": when}))


def test_continue_no_arg_resumes_most_recently_active_topic_against_fake_binary(
    isolated_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_claude_on_path: tuple[Path],
) -> None:
    del fake_claude_on_path  # fixture sets PATH/FAKE_CLAUDE_HOME
    from remory.commands.init_cmd import run_init

    run_init(topic_name="workout", schema_name="workout")
    run_init(topic_name="coaching", schema_name="coaching")
    data_topics = isolated_xdg / "data" / "topics"
    older = data_topics / "workout"
    newer = data_topics / "coaching"

    _set_last_chat(older, datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    _set_last_chat(newer, datetime(2026, 6, 1, 9, 0, tzinfo=UTC))

    argv_dump = isolated_xdg / "argv.dump"
    monkeypatch.setenv("FAKE_CLAUDE_ARGV_DUMP", str(argv_dump))

    from typer.testing import CliRunner

    from remory.cli import app

    runner = CliRunner()
    result = runner.invoke(app, ["continue"])
    assert result.exit_code == 0, result.output

    # The more-recently-active topic (coaching) was resumed: it captured a
    # raw entry and its pending counter ticked up.
    newer_entries = list_raw(newer, status=RawStatus.PENDING)
    assert len(newer_entries) == 1
    assert read_meta(newer).pending_count == 1

    # The older topic was left untouched.
    assert list_raw(older, status=RawStatus.PENDING) == []
    assert read_meta(older).pending_count == 0

    # The chat was launched with --resume (the underlying claude flag).
    argv = argv_dump.read_text(encoding="utf-8").splitlines()
    assert "--resume" in argv
