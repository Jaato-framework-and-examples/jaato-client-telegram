"""Which server errors the person sees in the chat (#54).

THE RULE.  An error is shown in the chat only when it answers something the
person did: a message they sent, or a command they typed.  Everything else (an
error answering one of the bot's own background requests, or one the bot cannot
attribute to any request) is logged at WARNING with the chat, the session, the
request id (``-`` when there is none) and the message.  Nothing is dropped
silently.

HOW AN ERROR IS ATTRIBUTED.  By request id, never by message text.  Since
protocol 1.68 (jaato #2470 / PR #2471) the daemon stamps the id of the request
it is handling onto every ``SystemMessageEvent`` and ``ErrorEvent`` it sends to
that client while handling it.  ``SendMessageRequest`` carries a
``request_id`` since 1.68 as well.  The bot gives every message it sends an id
(:meth:`SessionPool.send_message`) and records, per chat, the ids of the
messages the PERSON sent (:class:`PersonRequests`).  An error whose
``request_id`` is one of those answers the person; any other id is the bot's
own; no id means the daemon could not attribute it either.

What the daemon does NOT stamp, by design (PR #2471): what a running turn emits
later from its model thread, the SDK's reconnect ``set_workspace`` and
``ClientConfigRequest`` (they carry no id), and another client's requests.  So
a refusal of either reconnect request is unattributable and is logged, never
shown.

SESSION-FATAL EVENTS ALWAYS SHOW, whatever their request id
(:func:`session_fatal_reason`):

- ``SessionTerminatedEvent`` with ``reason`` ``"error"`` (the daemon's single
  error-termination chokepoint, ``_emit_error_termination``: a failed turn
  whose session is torn down; carries ``error_type`` / ``error_summary``),
  ``"budget_exhausted"`` (the session refuses every later turn) or
  ``"repetition_detected"`` (``repetition_control`` ended the session).
- ``ErrorEvent`` with ``recoverable=False``: in the daemon, every such site is
  a session that cannot start (no model bound, provider connect or
  authentication failure).

``AgentErrorEvent`` always precedes ``SessionTerminatedEvent(reason="error")``
and carries the same cause; the renderer logs it and shows the terminated
event, so the person sees the failure once.

THE PROTOCOL FLOOR.  A daemon below 1.68 stamps nothing, so every error would
be unattributable and none would show.  The per-chat client is therefore built
with ``min_protocol_version=PROTOCOL_FLOOR``: an older daemon is refused at
connect, by name (``IncompatibleServerError``), instead of the bot silently
hiding every error.
"""

from __future__ import annotations

import logging
import uuid
from collections import deque
from typing import Any

# jaato_sdk ships no py.typed marker (every module importing it reports this).
from jaato_sdk.events import EventType  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)

#: The first protocol on which the daemon stamps error answers with the
#: request id (jaato #2470) and ``SendMessageRequest`` carries one.
PROTOCOL_FLOOR = "1.68"

#: How many of the person's request ids a chat remembers.  An error answers a
#: request within its turn, so this only has to outlast a long steered turn; an
#: id evicted before its answer arrives makes that answer unattributable, which
#: is logged at WARNING like any other.
PERSON_REQUESTS_PER_CHAT = 256

#: ``SessionTerminatedEvent.reason`` values that end the session with a cause
#: the person must see.  ``natural`` / ``client_request`` / ``stopped`` /
#: ``cascade_cancelled`` are not errors.
FATAL_TERMINATION_REASONS = frozenset({"error", "budget_exhausted", "repetition_detected"})


def new_request_id() -> str:
    """A fresh correlation id for one request the bot sends."""
    return f"tg-{uuid.uuid4().hex}"


class PersonRequests:
    """The request ids of what the person did, per chat.

    Written by :meth:`SessionPool.send_message` for every message the person
    sent (typed commands included), read by the renderer to decide whether an
    error answers the person.
    """

    def __init__(self, per_chat: int = PERSON_REQUESTS_PER_CHAT) -> None:
        if per_chat < 1:
            raise ValueError(f"per_chat must be at least 1, got {per_chat}")
        self._per_chat = per_chat
        self._ids: dict[int, deque[str]] = {}

    def record(self, chat_id: int, request_id: str) -> None:
        """Remember ``request_id`` as something the person in ``chat_id`` did."""
        if not request_id:
            raise ValueError("a person's request id must be a non-empty string")
        ids = self._ids.get(chat_id)
        if ids is None:
            ids = deque(maxlen=self._per_chat)
            self._ids[chat_id] = ids
        ids.append(request_id)

    def owns(self, chat_id: int, request_id: str | None) -> bool:
        """Whether ``request_id`` is one the person in ``chat_id`` sent."""
        if not request_id:
            return False
        ids = self._ids.get(chat_id)
        return ids is not None and request_id in ids

    def forget(self, chat_id: int) -> None:
        """Drop every id remembered for ``chat_id`` (its session was dropped)."""
        self._ids.pop(chat_id, None)


def _type_of(event: Any) -> Any:
    event_type = getattr(event, "type", None)
    return getattr(event_type, "value", event_type)


def session_fatal_reason(event: Any) -> str | None:
    """Why ``event`` is session-fatal, or ``None`` when it is not.

    Decided on structured fields only (``type``, ``reason``, ``recoverable``),
    never on message text.  See the module docstring for the list.
    """
    event_type = _type_of(event)
    if event_type == EventType.SESSION_TERMINATED.value:
        reason = getattr(event, "reason", None)
        if reason in FATAL_TERMINATION_REASONS:
            return f"session terminated: {reason}"
        return None
    if event_type == EventType.ERROR.value and getattr(event, "recoverable", True) is False:
        return "unrecoverable error"
    return None


def describe(event: Any) -> str:
    """The text of an error event, for the log line."""
    event_type = _type_of(event)
    if event_type == EventType.ERROR.value:
        error_type = getattr(event, "error_type", "") or ""
        error = getattr(event, "error", "") or ""
        return f"{error_type}: {error}" if error_type else error
    if event_type == EventType.AGENT_ERROR.value:
        return f"{getattr(event, 'error_type', '')}: {getattr(event, 'error_summary', '')}"
    return str(getattr(event, "message", "") or "")


def log_unshown(chat_id: int, event: Any, why: str) -> None:
    """Log an error the chat does not show, with enough to trace it."""
    logger.warning(
        "error not shown in chat %s (%s): session=%s request_id=%s type=%s: %s",
        chat_id,
        why,
        getattr(event, "session_id", "") or "-",
        getattr(event, "request_id", None) or "-",
        _type_of(event),
        describe(event),
    )
