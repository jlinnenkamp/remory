"""Tests for ``remory chat`` (D1 fork+wait, D2 SessionEnd, D6 preconditions)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from remory import paths, transcripts
from remory.backends.base import ChatResult
from remory.cli.errors import TopicIncompleteError, TopicMissingError
from remory.commands.chat_cmd import run_chat
from remory.commands.init_cmd import run_init
from remory.locking import is_locked, topic_lock
from remory.raw import RawSource, RawStatus, list_raw
from remory.topic import read_meta
from tests.fakes.fake_backend import FakeBackend


@pytest.fixture
def isolated_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    monkeypatch.setenv("REMORY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("REMORY_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("REMORY_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("REMORY_CONFIG_FILE", raising=False)
    yield tmp_path


def _write_jsonl(path: Path, *, session_id: str) -> None:
    """Write a tiny canonical user/assistant transcript to ``path``."""
    import json

    user = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        "uuid": "u-1",
        "timestamp": "2026-05-09T09:30:00.000Z",
        "sessionId": session_id,
        "isSidechain": False,
    }
    assistant = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "hello!"}],
        },
        "uuid": "a-1",
        "timestamp": "2026-05-09T09:30:01.000Z",
        "sessionId": session_id,
        "isSidechain": False,
    }
    path.write_text(json.dumps(user) + "\n" + json.dumps(assistant) + "\n", encoding="utf-8")


def _seed_topic(isolated_xdg: Path) -> Path:
    """Initialise a real topic via the init stub; return its dir."""
    run_init(topic_name="workout", schema_name="workout")
    return isolated_xdg / "data" / "topics" / "workout"


# ---------------------------------------------------------------------------
# D6 — three precondition cases
# ---------------------------------------------------------------------------


def test_run_chat_raises_topic_missing_when_topic_does_not_exist(
    isolated_xdg: Path,
) -> None:
    del isolated_xdg
    with pytest.raises(TopicMissingError) as ei:
        run_chat(
            topic_name="nope",
            continue_session=False,
            backend_factory=FakeBackend,
        )
    assert ei.value.name == "nope"


def test_run_chat_raises_topic_incomplete_when_meta_yaml_missing(
    isolated_xdg: Path,
) -> None:
    topic_dir = _seed_topic(isolated_xdg)
    paths.meta_file(topic_dir).unlink()
    with pytest.raises(TopicIncompleteError):
        run_chat(
            topic_name="workout",
            continue_session=False,
            backend_factory=FakeBackend,
        )


def test_run_chat_raises_topic_incomplete_when_state_md_missing(
    isolated_xdg: Path,
) -> None:
    topic_dir = _seed_topic(isolated_xdg)
    paths.state_file(topic_dir).unlink()
    with pytest.raises(TopicIncompleteError):
        run_chat(
            topic_name="workout",
            continue_session=False,
            backend_factory=FakeBackend,
        )


# ---------------------------------------------------------------------------
# D1 — fork+wait lock invariant
# ---------------------------------------------------------------------------


def test_run_chat_holds_lock_during_subprocess_and_releases_on_return(
    isolated_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The parent must hold the topic lock across the subprocess and
    through the post-exit raw-write; on return, the lock is released.
    """
    topic_dir = _seed_topic(isolated_xdg)

    # Drive the fake backend's chat() to write a transcript to the
    # FAKE_CLAUDE_HOME projects dir we control. We bypass the subprocess
    # path entirely by using FakeBackend; it returns a ChatResult and
    # the parent's transcript_path/locator runs normally.
    home = isolated_xdg / "claude_home"
    (home / "projects").mkdir(parents=True)
    monkeypatch.setenv("FAKE_CLAUDE_HOME", str(home))
    encoded = transcripts.encode_cwd_for_claude(topic_dir.resolve())
    pdir = home / "projects" / encoded
    pdir.mkdir(parents=True)
    transcript_path = pdir / "session-aaa.jsonl"
    _write_jsonl(transcript_path, session_id="session-aaa")

    chat_result = ChatResult(
        exit_code=0,
        session_id="session-aaa",
        transcript_path=transcript_path,
        duration_seconds=1.0,
        cwd=topic_dir,
    )
    backend = FakeBackend(chat_result=chat_result)

    # While running, an external acquirer would be locked out — the
    # FakeBackend's chat() doesn't fork a real subprocess so we can't
    # observe mid-run; verify post-return that lock is free and that the
    # raw-write happened.
    run_chat(
        topic_name="workout",
        continue_session=False,
        backend_factory=lambda: backend,
    )

    # Lock released on return.
    assert is_locked(topic_dir) is False

    # Raw entry written.
    entries = list_raw(topic_dir, status=RawStatus.PENDING)
    assert len(entries) == 1
    assert entries[0].frontmatter.session_id == "session-aaa"
    assert entries[0].frontmatter.source is RawSource.CHAT


def test_run_chat_raises_lock_busy_when_another_process_holds_lock(
    isolated_xdg: Path,
) -> None:
    from remory.locking import LockBusyError

    topic_dir = _seed_topic(isolated_xdg)
    backend = FakeBackend(
        chat_result=ChatResult(
            exit_code=0,
            session_id=None,
            transcript_path=None,
            duration_seconds=0.0,
            cwd=topic_dir,
        )
    )
    with topic_lock(topic_dir, timeout=0.0), pytest.raises(LockBusyError):
        run_chat(
            topic_name="workout",
            continue_session=False,
            backend_factory=lambda: backend,
        )


# ---------------------------------------------------------------------------
# Threshold suggestion
# ---------------------------------------------------------------------------


def test_run_chat_prints_threshold_suggestion_at_or_above_trigger(
    isolated_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    topic_dir = _seed_topic(isolated_xdg)
    # Bump pending_count to trigger - 1 so the next chat tips it over.
    from remory.topic import write_meta

    meta = read_meta(topic_dir)
    threshold = 3  # workout schema sleep.trigger_threshold
    new_meta = meta.model_copy(update={"pending_count": threshold - 1})
    with topic_lock(topic_dir, timeout=0.0):
        write_meta(topic_dir, new_meta)

    home = isolated_xdg / "claude_home"
    (home / "projects").mkdir(parents=True)
    monkeypatch.setenv("FAKE_CLAUDE_HOME", str(home))
    encoded = transcripts.encode_cwd_for_claude(topic_dir.resolve())
    pdir = home / "projects" / encoded
    pdir.mkdir(parents=True)
    transcript_path = pdir / "session-bbb.jsonl"
    _write_jsonl(transcript_path, session_id="session-bbb")

    chat_result = ChatResult(
        exit_code=0,
        session_id="session-bbb",
        transcript_path=transcript_path,
        duration_seconds=2.0,
        cwd=topic_dir,
    )
    backend = FakeBackend(chat_result=chat_result)
    run_chat(
        topic_name="workout",
        continue_session=False,
        backend_factory=lambda: backend,
    )
    out = capsys.readouterr().out
    assert "remory sleep workout" in out


def test_run_chat_resume_flag_passes_through_to_backend(
    isolated_xdg: Path,
) -> None:
    topic_dir = _seed_topic(isolated_xdg)
    backend = FakeBackend(
        chat_result=ChatResult(
            exit_code=1,  # non-zero → no raw-write, just check the call kwargs
            session_id=None,
            transcript_path=None,
            duration_seconds=0.0,
            cwd=topic_dir,
        )
    )
    run_chat(
        topic_name="workout",
        continue_session=True,
        backend_factory=lambda: backend,
    )
    # Phase 6 added the agent kwarg; chat_cmd always passes agent=None
    # (the wizard launch path is the only one passing agent="wizard").
    assert backend.chat_calls == [
        {"cwd": topic_dir, "resume": True, "agent": None, "initial_prompt": None}
    ]


# ---------------------------------------------------------------------------
# Capture-failure visibility (review finding #2): a clean exit whose
# transcript is missing/unreadable must surface a recoverable message on
# stderr rather than failing silently.
# ---------------------------------------------------------------------------


def test_run_chat_clean_exit_missing_session_id_warns_on_stderr_and_writes_no_raw(
    isolated_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    topic_dir = _seed_topic(isolated_xdg)
    before = read_meta(topic_dir).pending_count

    home = isolated_xdg / "claude_home"
    (home / "projects").mkdir(parents=True)
    monkeypatch.setenv("FAKE_CLAUDE_HOME", str(home))
    encoded = transcripts.encode_cwd_for_claude(topic_dir.resolve())
    pdir = home / "projects" / encoded
    pdir.mkdir(parents=True)
    transcript_path = pdir / "session-ccc.jsonl"
    _write_jsonl(transcript_path, session_id="session-ccc")

    backend = FakeBackend(
        chat_result=ChatResult(
            exit_code=0,
            session_id=None,  # clean exit but no session_id
            transcript_path=transcript_path,
            duration_seconds=1.0,
            cwd=topic_dir,
        )
    )
    run_chat(
        topic_name="workout",
        continue_session=False,
        backend_factory=lambda: backend,
    )

    captured = capsys.readouterr()
    assert "Couldn't save this conversation to workout" in captured.err
    assert str(transcript_path) in captured.err
    assert "Captured chat as" not in captured.out

    assert list_raw(topic_dir, status=RawStatus.PENDING) == []
    assert read_meta(topic_dir).pending_count == before


def test_run_chat_clean_exit_missing_transcript_path_warns_cannot_recover_and_writes_no_raw(
    isolated_xdg: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    topic_dir = _seed_topic(isolated_xdg)
    before = read_meta(topic_dir).pending_count

    backend = FakeBackend(
        chat_result=ChatResult(
            exit_code=0,
            session_id=None,
            transcript_path=None,  # nothing to recover
            duration_seconds=1.0,
            cwd=topic_dir,
        )
    )
    run_chat(
        topic_name="workout",
        continue_session=False,
        backend_factory=lambda: backend,
    )

    captured = capsys.readouterr()
    assert "Couldn't save this conversation to workout" in captured.err
    assert "couldn't find the Claude transcript" in captured.err
    assert "Captured chat as" not in captured.out

    assert list_raw(topic_dir, status=RawStatus.PENDING) == []
    assert read_meta(topic_dir).pending_count == before


def test_run_chat_clean_exit_transcript_parse_error_warns_with_path_and_writes_no_raw(
    isolated_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    topic_dir = _seed_topic(isolated_xdg)
    before = read_meta(topic_dir).pending_count

    home = isolated_xdg / "claude_home"
    (home / "projects").mkdir(parents=True)
    monkeypatch.setenv("FAKE_CLAUDE_HOME", str(home))
    encoded = transcripts.encode_cwd_for_claude(topic_dir.resolve())
    pdir = home / "projects" / encoded
    pdir.mkdir(parents=True)
    transcript_path = pdir / "session-ddd.jsonl"
    _write_jsonl(transcript_path, session_id="session-ddd")

    def _boom(_path: Path) -> str:
        raise transcripts.TranscriptParseError("unreadable")

    monkeypatch.setattr(transcripts, "to_markdown", _boom)

    backend = FakeBackend(
        chat_result=ChatResult(
            exit_code=0,
            session_id="session-ddd",
            transcript_path=transcript_path,
            duration_seconds=1.0,
            cwd=topic_dir,
        )
    )
    run_chat(
        topic_name="workout",
        continue_session=False,
        backend_factory=lambda: backend,
    )

    captured = capsys.readouterr()
    assert "Couldn't save this conversation to workout" in captured.err
    assert str(transcript_path) in captured.err
    assert "Captured chat as" not in captured.out

    assert list_raw(topic_dir, status=RawStatus.PENDING) == []
    assert read_meta(topic_dir).pending_count == before


def test_run_chat_success_path_writes_raw_and_prints_stdout_and_no_stderr_capture_warning(
    isolated_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    topic_dir = _seed_topic(isolated_xdg)

    home = isolated_xdg / "claude_home"
    (home / "projects").mkdir(parents=True)
    monkeypatch.setenv("FAKE_CLAUDE_HOME", str(home))
    encoded = transcripts.encode_cwd_for_claude(topic_dir.resolve())
    pdir = home / "projects" / encoded
    pdir.mkdir(parents=True)
    transcript_path = pdir / "session-eee.jsonl"
    _write_jsonl(transcript_path, session_id="session-eee")

    backend = FakeBackend(
        chat_result=ChatResult(
            exit_code=0,
            session_id="session-eee",
            transcript_path=transcript_path,
            duration_seconds=1.0,
            cwd=topic_dir,
        )
    )
    run_chat(
        topic_name="workout",
        continue_session=False,
        backend_factory=lambda: backend,
    )

    captured = capsys.readouterr()
    assert "Captured chat as" in captured.out
    assert "Couldn't save this conversation" not in captured.err
    assert len(list_raw(topic_dir, status=RawStatus.PENDING)) == 1


def test_run_chat_clean_exit_empty_transcript_stays_quiet_on_stderr(
    isolated_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    topic_dir = _seed_topic(isolated_xdg)

    home = isolated_xdg / "claude_home"
    (home / "projects").mkdir(parents=True)
    monkeypatch.setenv("FAKE_CLAUDE_HOME", str(home))
    encoded = transcripts.encode_cwd_for_claude(topic_dir.resolve())
    pdir = home / "projects" / encoded
    pdir.mkdir(parents=True)
    transcript_path = pdir / "session-fff.jsonl"
    _write_jsonl(transcript_path, session_id="session-fff")

    monkeypatch.setattr(transcripts, "to_markdown", lambda _path: "   ")

    backend = FakeBackend(
        chat_result=ChatResult(
            exit_code=0,
            session_id="session-fff",
            transcript_path=transcript_path,
            duration_seconds=1.0,
            cwd=topic_dir,
        )
    )
    run_chat(
        topic_name="workout",
        continue_session=False,
        backend_factory=lambda: backend,
    )

    captured = capsys.readouterr()
    assert "Couldn't save this conversation" not in captured.err
    assert list_raw(topic_dir, status=RawStatus.PENDING) == []


# ---------------------------------------------------------------------------
# D1 pin: chat_cmd owns the nudge; SessionEnd hook never prints it.
# ---------------------------------------------------------------------------


def test_chat_threshold_nudge_only_fires_in_chat_cmd_not_hook(
    isolated_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two-surface test (D1 / ADR-0007):

    1. Threshold-crossing run_chat() writes the nudge to stdout.
    2. The same crossing via the SessionEnd hook (in-process) produces
       no nudge — the hook never prints.

    Run (1) first via run_chat; (2) is the hook driven by the same
    threshold-crossing transcript fixture. Two separate topics avoid
    fixture cross-talk.
    """
    from remory.hooks.session_end import SessionEndInput
    from remory.hooks.session_end import run as run_hook
    from remory.locking import topic_lock
    from remory.topic import write_meta

    # ---- Surface 1: run_chat() emits the nudge -----------------------
    topic_dir = _seed_topic(isolated_xdg)
    threshold = 3  # workout schema sleep.trigger_threshold
    meta = read_meta(topic_dir)
    bumped = meta.model_copy(update={"pending_count": threshold - 1})
    with topic_lock(topic_dir, timeout=0.0):
        write_meta(topic_dir, bumped)

    home = isolated_xdg / "claude_home"
    (home / "projects").mkdir(parents=True)
    monkeypatch.setenv("FAKE_CLAUDE_HOME", str(home))
    encoded = transcripts.encode_cwd_for_claude(topic_dir.resolve())
    pdir = home / "projects" / encoded
    pdir.mkdir(parents=True)
    transcript_path = pdir / "session-nudge.jsonl"
    _write_jsonl(transcript_path, session_id="session-nudge")

    chat_result = ChatResult(
        exit_code=0,
        session_id="session-nudge",
        transcript_path=transcript_path,
        duration_seconds=1.0,
        cwd=topic_dir,
    )
    backend = FakeBackend(chat_result=chat_result)
    run_chat(
        topic_name="workout",
        continue_session=False,
        backend_factory=lambda: backend,
    )
    chat_out = capsys.readouterr().out
    assert "remory sleep workout" in chat_out, "chat_cmd MUST print the nudge"

    # ---- Surface 2: SessionEnd hook emits NOTHING --------------------
    # Build a second topic so the duplicate session-id guard does not
    # fire when the hook runs (the previous write already used
    # ``session-nudge``).
    run_init(topic_name="coaching", schema_name="coaching")
    topic2 = isolated_xdg / "data" / "topics" / "coaching"
    # Set its pending to threshold-1 too (coaching threshold is 3 as well).
    meta2 = read_meta(topic2)
    bumped2 = meta2.model_copy(update={"pending_count": threshold - 1})
    with topic_lock(topic2, timeout=0.0):
        write_meta(topic2, bumped2)

    encoded2 = transcripts.encode_cwd_for_claude(topic2.resolve())
    pdir2 = home / "projects" / encoded2
    pdir2.mkdir(parents=True, exist_ok=True)
    transcript_path2 = pdir2 / "session-hook.jsonl"
    _write_jsonl(transcript_path2, session_id="session-hook")

    capsys.readouterr()  # drain
    outcome = run_hook(
        SessionEndInput(
            cwd=topic2,
            session_id="session-hook",
            transcript_path=transcript_path2,
        )
    )
    assert outcome.status == "wrote"
    # Confirm the hook actually crossed the threshold too.
    after = read_meta(topic2)
    assert after.pending_count >= threshold
    hook_capture = capsys.readouterr()
    assert "remory sleep" not in hook_capture.out
    assert "remory sleep" not in hook_capture.err
    assert "pending entries" not in hook_capture.out
    assert "pending entries" not in hook_capture.err
