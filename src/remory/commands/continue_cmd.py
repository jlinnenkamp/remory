"""``remory continue`` — resume the most recent conversation (or a topic).

A returning user's most common action is "continue my last conversation".
This command is a thin front door over ``remory chat <topic> --continue``:

* ``remory continue`` (no arg) resolves the most-recently-active topic (by
  ``meta.last_chat``) and resumes its latest session.
* ``remory continue <topic>`` resumes that specific topic — the exact
  equivalent of ``remory chat <topic> --continue``.

All chat mechanics (preconditions, topic lock, transcript capture, meta
bump) live in :mod:`remory.commands.chat_cmd`; this module only resolves
the target and delegates.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from remory import config as cfgmod
from remory.backends.base import Backend
from remory.cli.errors import NoConversationsError
from remory.commands import chat_cmd
from remory.topic import TopicMetaError, load_topic

__all__ = ["run_continue"]

_log = logging.getLogger("remory.commands.continue")


def _resolve_recent_topic(data_dir: Path) -> str | None:
    """Return the name of the most-recently-active topic, or ``None``.

    Iterates ``data_dir/"topics"/*`` directories. Topics whose ``meta.yaml``
    fails to load are skipped (debug-logged) so one corrupt topic can't block
    ``continue``. Only topics with a non-``None`` ``meta.last_chat`` are
    eligible. The winner is the topic with the maximum ``last_chat``; ties
    break alphabetically by topic name for determinism.
    """
    topics_root = data_dir / "topics"
    if not topics_root.is_dir():
        return None

    candidates: list[tuple[datetime, str]] = []
    for topic_dir in sorted(topics_root.iterdir()):
        if not topic_dir.is_dir():
            continue
        try:
            topic = load_topic(topic_dir)
        except TopicMetaError as exc:
            _log.debug("continue: skipping topic %r with unloadable meta: %s", topic_dir.name, exc)
            continue
        last_chat = topic.meta.last_chat
        if last_chat is None:
            continue
        candidates.append((last_chat, topic_dir.name))

    if not candidates:
        return None

    best = max(t for t, _ in candidates)
    tied = sorted(name for t, name in candidates if t == best)
    return tied[0]


def run_continue(
    *,
    topic_name: str | None,
    backend_factory: Callable[[], Backend] | None = None,
) -> None:
    """Resume a conversation.

    Args:
        topic_name: the topic to resume; when ``None``, resolve the
            most-recently-active topic by ``meta.last_chat``.
        backend_factory: zero-arg callable returning a :class:`Backend`;
            test seam, forwarded to :func:`chat_cmd.run_chat`.

    Raises :class:`NoConversationsError` when ``topic_name`` is ``None`` and
    no topic has a prior chat to resume. Otherwise delegates to
    :func:`chat_cmd.run_chat` with ``continue_session=True``.
    """
    if topic_name is not None:
        chat_cmd.run_chat(
            topic_name=topic_name,
            continue_session=True,
            backend_factory=backend_factory,
        )
        return

    cfg = cfgmod.load_config()
    data_dir = cfgmod.resolve_data_dir(cfg)
    resolved = _resolve_recent_topic(data_dir)
    if resolved is None:
        raise NoConversationsError("no topic with a prior chat to resume")

    sys.stderr.write(f"Resuming your most recent conversation: {resolved}\n")
    chat_cmd.run_chat(
        topic_name=resolved,
        continue_session=True,
        backend_factory=backend_factory,
    )
