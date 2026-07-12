"""Tests for ``remory continue`` — recent-topic resolver and delegation."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from remory.cli.errors import NoConversationsError, format_error
from remory.commands import chat_cmd, continue_cmd
from remory.commands.continue_cmd import _resolve_recent_topic, run_continue
from remory.locking import topic_lock
from remory.schema import load_builtin
from remory.topic import Knobs, TopicMeta, write_meta


@pytest.fixture
def isolated_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    monkeypatch.setenv("REMORY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("REMORY_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("REMORY_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("REMORY_CONFIG_FILE", raising=False)
    yield tmp_path


def _make_topic(topics_root: Path, name: str, *, last_chat: datetime | None) -> Path:
    """Create ``topics_root/name`` with a valid meta.yaml carrying ``last_chat``."""
    schema = load_builtin("job-profile")
    topic_dir = topics_root / name
    topic_dir.mkdir(parents=True, exist_ok=True)
    meta = TopicMeta(
        schema="job-profile",
        schema_version=schema.version,
        created=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
        last_chat=last_chat,
        knobs=Knobs(tone=schema.defaults.tone, strictness=schema.defaults.strictness),
    )
    with topic_lock(topic_dir):
        write_meta(topic_dir, meta)
    return topic_dir


# ---------------------------------------------------------------------------
# _resolve_recent_topic
# ---------------------------------------------------------------------------


def test_resolve_recent_topic_returns_topic_with_max_last_chat(tmp_path: Path) -> None:
    topics_root = tmp_path / "topics"
    _make_topic(topics_root, "older", last_chat=datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    _make_topic(topics_root, "newer", last_chat=datetime(2026, 6, 1, 9, 0, tzinfo=UTC))
    assert _resolve_recent_topic(tmp_path) == "newer"


def test_resolve_recent_topic_excludes_topics_with_none_last_chat(tmp_path: Path) -> None:
    topics_root = tmp_path / "topics"
    _make_topic(topics_root, "never-chatted", last_chat=None)
    _make_topic(topics_root, "chatted", last_chat=datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    assert _resolve_recent_topic(tmp_path) == "chatted"


def test_resolve_recent_topic_breaks_ties_alphabetically(tmp_path: Path) -> None:
    topics_root = tmp_path / "topics"
    same = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)
    _make_topic(topics_root, "zebra", last_chat=same)
    _make_topic(topics_root, "alpha", last_chat=same)
    assert _resolve_recent_topic(tmp_path) == "alpha"


def test_resolve_recent_topic_skips_topic_with_unparseable_meta_without_crashing(
    tmp_path: Path,
) -> None:
    topics_root = tmp_path / "topics"
    _make_topic(topics_root, "good", last_chat=datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    corrupt = topics_root / "corrupt"
    corrupt.mkdir(parents=True, exist_ok=True)
    (corrupt / "meta.yaml").write_text("broken: [unclosed\n", encoding="utf-8")
    assert _resolve_recent_topic(tmp_path) == "good"


def test_resolve_recent_topic_returns_none_when_no_eligible_topic(tmp_path: Path) -> None:
    topics_root = tmp_path / "topics"
    _make_topic(topics_root, "never-chatted", last_chat=None)
    assert _resolve_recent_topic(tmp_path) is None


# ---------------------------------------------------------------------------
# run_continue
# ---------------------------------------------------------------------------


def test_run_continue_no_arg_with_no_eligible_topic_raises_no_conversations_exit_2(
    isolated_xdg: Path,
) -> None:
    del isolated_xdg  # empty data dir → no topics
    with pytest.raises(NoConversationsError) as ei:
        run_continue(topic_name=None)
    message, code = format_error(ei.value, data_dir=Path("/unused"))
    assert code == 2
    assert message == (
        "No conversations yet — start one with 'remory chat <topic>'.\n"
        "See 'remory topics' for what's set up.\n"
    )


def test_run_continue_with_explicit_topic_delegates_without_consulting_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def _fake_run_chat(
        *,
        topic_name: str,
        continue_session: bool,
        backend_factory: object = None,
    ) -> None:
        captured["topic_name"] = topic_name
        captured["continue_session"] = continue_session

    def _explode(_data_dir: Path) -> str | None:
        raise AssertionError("resolver must not be consulted when a topic is given")

    monkeypatch.setattr(chat_cmd, "run_chat", _fake_run_chat)
    monkeypatch.setattr(continue_cmd, "_resolve_recent_topic", _explode)

    run_continue(topic_name="X")
    assert captured == {"topic_name": "X", "continue_session": True}


def test_run_continue_no_arg_delegates_with_resolved_name_and_continue(
    isolated_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    topics_root = isolated_xdg / "data" / "topics"
    _make_topic(topics_root, "older", last_chat=datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    _make_topic(topics_root, "newer", last_chat=datetime(2026, 6, 1, 9, 0, tzinfo=UTC))

    captured: dict[str, object] = {}

    def _fake_run_chat(
        *,
        topic_name: str,
        continue_session: bool,
        backend_factory: object = None,
    ) -> None:
        captured["topic_name"] = topic_name
        captured["continue_session"] = continue_session

    monkeypatch.setattr(chat_cmd, "run_chat", _fake_run_chat)

    run_continue(topic_name=None)
    assert captured == {"topic_name": "newer", "continue_session": True}
    assert capsys.readouterr().err == "Resuming your most recent conversation: newer\n"
