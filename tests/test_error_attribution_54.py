"""An error shows in the chat only when it answers what the person did (#54).

The daemon says which request an error answers by stamping its ``request_id``
(protocol 1.68, jaato #2470). These tests run the REAL ``SessionPool.send_message``
(which gives every message an id and records the person's), the REAL
``ResponseRenderer`` and the REAL ``/start`` handler against a fake daemon that
echoes the id the way 1.68 does. Telegram is a mock; what reaches the chat is
what ``message.answer`` was called with.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
from jaato_sdk.events import (
    AgentErrorEvent,
    AgentOutputEvent,
    AgentStatusChangedEvent,
    ErrorEvent,
    SessionTerminatedEvent,
    SystemMessageEvent,
)

from jaato_client_telegram.chat_pump import ChatPump, PumpItem
from jaato_client_telegram.config import JaatoWSConfig
from jaato_client_telegram.handlers.commands import cmd_start
from jaato_client_telegram.renderer import ResponseRenderer
from jaato_client_telegram.request_attribution import PROTOCOL_FLOOR
from jaato_client_telegram.session_pool import SessionMetadata, SessionPool

CHAT = 4242
SESSION = "sess-54"


class FakeDaemon:
    """A per-chat client whose daemon answers each message with ``reply(request_id)``.

    ``request_id`` is what the message carried on the wire (``None`` when it
    carried none), so a reply that echoes it is what a 1.68 daemon sends.
    """

    def __init__(self, reply: Callable[[str | None], list[Any]]) -> None:
        self._reply = reply
        self._queued: list[Any] = []
        self.sent: list[tuple[str, str | None]] = []  # (text, request_id) on the wire

    async def send_message(self, text: str, attachments: Any = None, **kwargs: Any) -> None:
        request_id = kwargs.get("request_id")
        self.sent.append((text, request_id))
        self._queued.extend(self._reply(request_id))

    async def _stream(self):
        while self._queued:
            yield self._queued.pop(0)

    def events(self):
        return self._stream()


def _pool(daemon: FakeDaemon) -> SessionPool:
    pool = SessionPool(ws_config=JaatoWSConfig(url="ws://127.0.0.1:1"))
    now = datetime.now()
    pool._sessions[CHAT] = SessionMetadata(
        session_id=SESSION,
        created_at=now,
        last_activity=now,
        client=daemon,  # type: ignore[arg-type]
    )
    return pool


def _message() -> MagicMock:
    msg = MagicMock()
    msg.answer = AsyncMock(return_value=MagicMock())
    msg.reply = AsyncMock(return_value=MagicMock())
    msg.bot.send_chat_action = AsyncMock()
    msg.chat.id = CHAT
    msg.message_thread_id = None
    msg.is_topic_message = False
    return msg


def _chat(msg: MagicMock) -> str:
    """Everything the chat was sent, as one string."""
    return "\n".join(str(c.args[0]) for c in msg.answer.call_args_list if c.args)


def _turn(*errors: Any) -> list[Any]:
    """A turn that starts, carries ``errors``, replies and goes idle."""
    return [
        AgentStatusChangedEvent(agent_id="main", status="active", session_id=SESSION),
        *errors,
        AgentOutputEvent(agent_id="main", source="model", text="Here you go.", mode="write"),
        AgentStatusChangedEvent(agent_id="main", status="idle", session_id=SESSION),
    ]


async def _send_and_render(pool: SessionPool, msg: MagicMock, *, by_person: bool) -> None:
    await pool.send_message(SESSION, "hello", by_person=by_person)
    await ResponseRenderer().stream_response(
        msg,
        await pool.events(SESSION),
        person_requests=pool.person_requests,
    )


@pytest.mark.asyncio
async def test_an_error_answering_the_persons_message_shows():
    """The person's message goes out with an id; the error that echoes it shows."""
    daemon = FakeDaemon(
        lambda rid: [
            SystemMessageEvent(
                message="attachment refused: too large",
                style="error",
                request_id=rid,
                session_id=SESSION,
            ),
            ErrorEvent(error="the message was empty", error_type="ValueError", request_id=rid),
        ]
    )
    pool = _pool(daemon)
    msg = _message()

    await _send_and_render(pool, msg, by_person=True)

    ((_text, sent_id),) = daemon.sent
    assert isinstance(sent_id, str) and sent_id, "the person's message carried no request_id"
    chat = _chat(msg)
    assert "attachment refused: too large" in chat
    assert "the message was empty" in chat


@pytest.mark.asyncio
async def test_an_error_answering_a_typed_command_shows():
    """/start sends the welcome prompt as the PERSON's request: its error shows."""
    daemon = FakeDaemon(
        lambda rid: _turn(
            SystemMessageEvent(
                message="Prompt not found: welcome",
                style="error",
                request_id=rid,
                session_id=SESSION,
            )
        )
    )
    pool = _pool(daemon)
    pool.get_or_create_session = AsyncMock(return_value=SESSION)  # type: ignore[method-assign]
    pool.claim_first_contact = lambda chat_id: True  # type: ignore[method-assign]
    msg = _message()

    await cmd_start(msg, pool, ResponseRenderer())

    ((_text, sent_id),) = daemon.sent
    assert isinstance(sent_id, str) and sent_id, "/start's prompt carried no request_id"
    assert "Prompt not found: welcome" in _chat(msg)


@pytest.mark.asyncio
async def test_an_error_answering_a_bot_background_request_is_logged_not_shown(caplog):
    """An error answering one of the bot's OWN requests (a reminder wake, a refused
    background command) never reaches the chat; it is logged at WARNING with the
    chat, session and request id."""
    daemon = FakeDaemon(
        lambda rid: _turn(
            SystemMessageEvent(
                message="references is not available in this session",
                style="error",
                request_id=rid,
                session_id=SESSION,
            ),
            ErrorEvent(
                error="wake refused", error_type="StateError", request_id=rid, session_id=SESSION
            ),
        )
    )
    pool = _pool(daemon)
    msg = _message()

    with caplog.at_level(logging.WARNING, logger="jaato_client_telegram.request_attribution"):
        await _send_and_render(pool, msg, by_person=False)

    ((_text, bot_id),) = daemon.sent
    assert isinstance(bot_id, str) and bot_id
    chat = _chat(msg)
    assert "references is not available" not in chat
    assert "wake refused" not in chat
    assert "Here you go." in chat, "a background error must not end the turn"
    logged = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "references is not available" in m and bot_id in m and SESSION in m for m in logged
    ), logged
    assert any("wake refused" in m and bot_id in m for m in logged), logged


@pytest.mark.asyncio
async def test_an_unattributable_error_is_logged_not_shown(caplog):
    """An error with no request id (a refused reconnect set_workspace or
    ClientConfigRequest, or what a running turn emits) is logged, not shown, even
    in the middle of the person's own turn."""
    daemon = FakeDaemon(
        lambda rid: _turn(
            ErrorEvent(
                error="set_workspace: path outside the boundary",
                error_type="RelativePathAcrossBoundary",
                session_id=SESSION,
            ),
            SystemMessageEvent(
                message="Auth verification failed: expired", style="error", session_id=SESSION
            ),
        )
    )
    pool = _pool(daemon)
    msg = _message()

    with caplog.at_level(logging.WARNING, logger="jaato_client_telegram.request_attribution"):
        await _send_and_render(pool, msg, by_person=True)

    chat = _chat(msg)
    assert "set_workspace" not in chat
    assert "Auth verification failed" not in chat
    assert "Here you go." in chat, "an unattributable error must not end the turn"
    logged = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "set_workspace: path outside the boundary" in m and "request_id=-" in m and SESSION in m
        for m in logged
    ), logged
    assert any("Auth verification failed" in m and "request_id=-" in m for m in logged), logged


@pytest.mark.asyncio
@pytest.mark.parametrize("by_person", [True, False])
async def test_a_session_fatal_error_always_shows(by_person):
    """A session the daemon tore down after a failed turn (AgentErrorEvent then
    SessionTerminatedEvent reason=error, both unstamped: the model thread sent
    them) shows, whoever's request the turn answered."""
    daemon = FakeDaemon(
        lambda rid: [
            AgentStatusChangedEvent(agent_id="main", status="active", session_id=SESSION),
            ErrorEvent(error="402 Payment Required", error_type="APIError", session_id=SESSION),
            AgentErrorEvent(
                agent_id="main",
                session_id=SESSION,
                error_type="APIError",
                error_summary="402 Payment Required",
            ),
            SessionTerminatedEvent(
                session_id=SESSION,
                reason="error",
                error_type="APIError",
                error_summary="402 Payment Required",
            ),
        ]
    )
    pool = _pool(daemon)
    msg = _message()

    await pool.send_message(SESSION, "hello", by_person=by_person)
    ctx = await ResponseRenderer().stream_response(
        msg,
        await pool.events(SESSION),
        person_requests=pool.person_requests,
    )

    chat = _chat(msg)
    assert "The session ended with an error" in chat
    assert "APIError: 402 Payment Required" in chat
    assert chat.count("402 Payment Required") == 1, "the failure must show once"
    assert ctx.session_errored is True


@pytest.mark.asyncio
async def test_an_unrecoverable_error_always_shows():
    """ErrorEvent(recoverable=False) (a session that cannot start) shows even with
    no request id."""
    daemon = FakeDaemon(
        lambda rid: [
            ErrorEvent(
                error="Failed to connect: provider down",
                error_type="ConnectionError",
                recoverable=False,
                session_id=SESSION,
            )
        ]
    )
    pool = _pool(daemon)
    msg = _message()

    await _send_and_render(pool, msg, by_person=False)

    assert "Failed to connect: provider down" in _chat(msg)


@pytest.mark.asyncio
async def test_the_pump_marks_only_the_persons_messages():
    """A message the person sent is recorded as theirs; a reminder wake is the bot's."""

    class Pool:
        def __init__(self) -> None:
            self.by_person: list[bool] = []

        def sync_thread(self, chat_id, thread_id):
            pass

        def claim_first_contact(self, chat_id):
            return False

        def current_thread(self, chat_id):
            return None

        async def send_message(self, session_id, text, attachments=None, *, by_person):
            self.by_person.append(by_person)

    pool = Pool()
    pump = ChatPump(pool, renderer=MagicMock(), bot=MagicMock())  # type: ignore[arg-type]
    submitted: list[PumpItem] = []
    pump.submit = submitted.append  # type: ignore[method-assign]

    await pump._deliver_mid_turn(PumpItem(chat_id=CHAT, message=_message(), text="hi"), SESSION)
    pump.wake(CHAT, "reminder fired")
    (wake_item,) = submitted
    await pump._deliver_mid_turn(wake_item, SESSION)

    assert pool.by_person == [True, False]


def test_the_chat_client_refuses_a_daemon_below_the_protocol_floor():
    """Below 1.68 the daemon stamps no error, so every error would be hidden: the
    per-chat client is built to refuse it at connect, by name."""
    pool = SessionPool(ws_config=JaatoWSConfig(url="ws://127.0.0.1:1"))
    assert PROTOCOL_FLOOR == "1.68"
    assert pool._make_client(CHAT)._min_protocol_version == PROTOCOL_FLOOR


@pytest.mark.asyncio
async def test_the_pump_forgets_a_session_that_ended_with_an_error():
    """After SessionTerminatedEvent(reason=error) the daemon has torn the session
    down: the pump forgets it so the next message starts fresh, instead of the old
    path of waiting out the stall timeout first."""
    from jaato_client_telegram.renderer import StreamingContext

    pool = MagicMock()
    pool.forget_session = AsyncMock()
    pump = ChatPump(pool, renderer=MagicMock(), bot=MagicMock())
    ctx = StreamingContext()
    ctx.session_errored = True

    await pump._post_turn(PumpItem(chat_id=CHAT, message=_message(), text="hi"), ctx)

    pool.forget_session.assert_awaited_once_with(CHAT)


@pytest.mark.asyncio
async def test_a_session_stopped_for_repetition_always_shows():
    """SessionTerminatedEvent(reason=repetition_detected) shows its structured
    reason; the session is not forgotten (it refuses no later turn)."""
    daemon = FakeDaemon(
        lambda rid: [
            AgentStatusChangedEvent(agent_id="main", status="active", session_id=SESSION),
            SessionTerminatedEvent(
                session_id=SESSION,
                reason="repetition_detected",
                details={"reason": "repeated read_file 5 times", "tool": "read_file"},
            ),
        ]
    )
    pool = _pool(daemon)
    msg = _message()

    await pool.send_message(SESSION, "hello", by_person=False)
    ctx = await ResponseRenderer().stream_response(
        msg,
        await pool.events(SESSION),
        person_requests=pool.person_requests,
    )

    assert "The session was stopped" in _chat(msg)
    assert "repeated read_file 5 times" in _chat(msg)
    assert ctx.session_errored is False
