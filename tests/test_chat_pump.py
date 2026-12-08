"""ChatPump: intra-turn steering (a mid-turn message is delivered into the LIVE
turn, not deferred to a new one) + turn serialization, ordering, error recovery.
"""

import asyncio
from types import SimpleNamespace

from jaato_client_telegram.chat_pump import ChatPump, OutboundAnchor, PumpItem
from jaato_client_telegram.host_tool_loader import ToolContext
from jaato_client_telegram.request_attribution import PersonRequests


# ---- fakes -----------------------------------------------------------------

class _Ctx:
    def __init__(self, stalled=False, turn_lost=False, budget_exhausted=False):
        self.stalled = stalled
        self.turn_lost = turn_lost
        self.budget_exhausted = budget_exhausted


class FakePool:
    def __init__(self):
        self.sent: list[tuple] = []          # (session_id, text, attachments)
        self.sessions: dict[int, str] = {}
        self.reattach: dict[int, bool] = {}
        self.welcomed: set[int] = set()
        self.forgotten: list[int] = []
        self.threads: dict[int, object] = {}
        self.send_fail_once = False
        self.by_person: list[bool] = []      # by_person of each send, in order
        self.person_requests = PersonRequests()

    def sync_thread(self, chat_id, tid):
        self.threads[chat_id] = tid

    def get_session_info(self, chat_id):
        return self.sessions.get(chat_id)

    async def get_or_create_session(self, chat_id):
        sid = self.sessions.get(chat_id) or f"sess-{chat_id}"
        self.sessions[chat_id] = sid
        return sid

    def took_reattach(self, chat_id):
        return self.reattach.get(chat_id, False)

    def claim_first_contact(self, chat_id):
        if chat_id in self.welcomed:
            return False
        self.welcomed.add(chat_id)
        return True

    async def send_message(self, session_id, text, attachments=None, *, by_person):
        if self.send_fail_once:
            self.send_fail_once = False
            raise RuntimeError("boom")
        self.sent.append((session_id, text, attachments))
        self.by_person.append(by_person)

    async def events(self, session_id):
        return iter(())

    def current_thread(self, chat_id):
        return self.threads.get(chat_id)

    def reconnect_count(self, chat_id):
        return 0

    async def forget_session(self, chat_id):
        self.forgotten.append(chat_id)


class FakeRenderer:
    def __init__(self):
        self.started: list[int] = []
        self.completed: list[int] = []
        self.release: dict[int, asyncio.Event] = {}
        self.ctx: dict[int, _Ctx] = {}
        self.awaiting = False

    def is_awaiting_user(self, chat_id):
        return self.awaiting

    def _ev(self, idx):
        return self.release.setdefault(idx, asyncio.Event())

    async def stream_response(self, initial_message, event_stream, thread_id_getter=None,
                              status_message=None, reconnect_getter=None, *,
                              person_requests):
        idx = len(self.started)
        self.started.append(idx)
        await self._ev(idx).wait()          # block the turn until the test releases it
        self.completed.append(idx)
        return self.ctx.get(idx, _Ctx(stalled=False))


class FakeBot:
    async def send_chat_action(self, chat_id, action, **kw):
        pass


class FakeMessage:
    def __init__(self, chat_id, text=""):
        self.chat = SimpleNamespace(id=chat_id, type="private")
        self.message_thread_id = None
        self.text = text
        self.bot = FakeBot()
        self.answers: list[str] = []
        self.replies: list[str] = []

    async def answer(self, text, parse_mode=None):
        self.answers.append(text)

    async def reply(self, text, parse_mode=None):
        self.replies.append(text)


async def _until(cond, timeout=2.0):
    for _ in range(int(timeout / 0.002)):
        if cond():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("condition not met in time")


def _item(chat_id, text, **kw):
    return PumpItem(chat_id=chat_id, message=FakeMessage(chat_id, text), text=text, **kw)


# ---- tests -----------------------------------------------------------------

def test_new_turn_delivers_and_renders():
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        pump = ChatPump(pool, rend)
        pump.submit(_item(1, "hello", apply_welcome=False))
        await _until(lambda: rend.started == [0] and len(pool.sent) == 1)
        assert pool.sent[0][1] == "hello"
        rend._ev(0).set()
        await _until(lambda: rend.completed == [0])
        await pump.shutdown()
    asyncio.run(run())


def test_mid_turn_message_is_steered_not_a_new_turn():
    """THE core behavior: a message that arrives while a turn streams is delivered
    to the live session (send_message) — NOT rendered as a second turn."""
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        pump = ChatPump(pool, rend)

        pump.submit(_item(1, "A", apply_welcome=False))
        # turn A is streaming (render 0 blocked), first send done
        await _until(lambda: rend.started == [0] and len(pool.sent) == 1)

        # B arrives mid-turn
        pump.submit(_item(1, "B", apply_welcome=False))
        await _until(lambda: len(pool.sent) == 2)

        assert pool.sent[1][1] == "B"          # B was delivered to the session…
        assert rend.started == [0]             # …and NO second stream_response spawned

        rend._ev(0).set()                      # end the (single) turn
        await _until(lambda: rend.completed == [0])
        await asyncio.sleep(0.01)
        assert rend.started == [0]             # still just one render, ever
        await pump.shutdown()
    asyncio.run(run())


def test_next_message_after_completion_starts_a_fresh_turn():
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        pump = ChatPump(pool, rend)

        pump.submit(_item(1, "A", apply_welcome=False))
        await _until(lambda: rend.started == [0] and len(pool.sent) == 1)
        rend._ev(0).set()
        await _until(lambda: rend.completed == [0])
        await asyncio.sleep(0.01)              # let the actor park between turns

        pump.submit(_item(1, "B", apply_welcome=False))
        await _until(lambda: rend.started == [0, 1] and len(pool.sent) == 2)
        assert pool.sent[1][1] == "B"          # B is a NEW turn, its own render
        rend._ev(1).set()
        await pump.shutdown()
    asyncio.run(run())


def test_error_notifies_and_actor_survives():
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        pool.send_fail_once = True
        pump = ChatPump(pool, rend)

        bad = _item(1, "A", apply_welcome=False)
        pump.submit(bad)
        # send_message raises → _handle_error notifies, no render happens
        await _until(lambda: any("Error" in a or "issue" in a for a in bad.message.answers))
        assert rend.started == []

        # actor recovered: a later message works
        pump.submit(_item(1, "B", apply_welcome=False))
        await _until(lambda: rend.started == [0] and pool.sent and pool.sent[-1][1] == "B")
        rend._ev(0).set()
        await pump.shutdown()
    asyncio.run(run())


def test_stall_forgets_session():
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        rend.ctx[0] = _Ctx(stalled=True)
        pump = ChatPump(pool, rend)
        item = _item(1, "A", apply_welcome=False)
        pump.submit(item)
        await _until(lambda: rend.started == [0])
        rend._ev(0).set()
        await _until(lambda: pool.forgotten == [1])
        assert any("stopped responding" in a for a in item.message.answers)
        await pump.shutdown()
    asyncio.run(run())


def test_turn_lost_to_reconnect_resends_once():
    """A turn lost to a mid-turn reconnect (ctx.turn_lost) is re-sent ONCE and
    re-rendered — the session is NOT forgotten and the user is NOT asked to resend."""
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        rend.ctx[0] = _Ctx(stalled=True, turn_lost=True)   # first render: turn lost
        rend.ctx[1] = _Ctx(stalled=False)                  # re-send: succeeds
        pump = ChatPump(pool, rend)
        item = _item(1, "A", apply_welcome=False)
        pump.submit(item)
        await _until(lambda: rend.started == [0])
        rend._ev(0).set()                                  # release the lost turn
        # The pump re-sends the same message and renders again.
        await _until(lambda: rend.started == [0, 1] and len(pool.sent) == 2)
        rend._ev(1).set()                                  # release the retry
        await _until(lambda: rend.completed == [0, 1])
        assert pool.sent[0][1] == pool.sent[1][1] == "A"   # same message, re-sent
        assert pool.forgotten == []                        # session kept
        assert not any("stopped responding" in a for a in item.message.answers)
        await pump.shutdown()
    asyncio.run(run())


def test_turn_lost_retry_also_fails_then_forgets():
    """If the re-send after a reconnect ALSO stalls, give up: reset + ask the user."""
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        rend.ctx[0] = _Ctx(stalled=True, turn_lost=True)   # lost to reconnect
        rend.ctx[1] = _Ctx(stalled=True)                   # retry also stalls
        pump = ChatPump(pool, rend)
        item = _item(1, "A", apply_welcome=False)
        pump.submit(item)
        await _until(lambda: rend.started == [0])
        rend._ev(0).set()
        await _until(lambda: rend.started == [0, 1])
        rend._ev(1).set()
        await _until(lambda: pool.forgotten == [1])
        assert any("stopped responding" in a for a in item.message.answers)
        await pump.shutdown()
    asyncio.run(run())


def test_budget_exhausted_forgets_session():
    """A budget_control ceiling (ctx.budget_exhausted) forgets the session so the
    next message starts fresh — and no generic stall notice (the 💸 hint came from
    the renderer)."""
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        rend.ctx[0] = _Ctx(budget_exhausted=True)
        pump = ChatPump(pool, rend)
        item = _item(1, "A", apply_welcome=False)
        pump.submit(item)
        await _until(lambda: rend.started == [0])
        rend._ev(0).set()
        await _until(lambda: pool.forgotten == [1])
        assert not any("stopped responding" in a for a in item.message.answers)
        await pump.shutdown()
    asyncio.run(run())


def test_welcome_prefix_applied_on_first_contact():
    async def run():
        from jaato_client_telegram.welcome_store import WELCOME_PREFIX
        pool, rend = FakePool(), FakeRenderer()
        pump = ChatPump(pool, rend)
        pump.submit(_item(1, "hi", apply_welcome=True))
        await _until(lambda: len(pool.sent) == 1)
        assert pool.sent[0][1] == WELCOME_PREFIX + "hi"
        rend._ev(0).set()
        await pump.shutdown()
    asyncio.run(run())


class RecordingBot:
    def __init__(self):
        self.sent: list[dict] = []
        self.typing = 0

    async def send_message(self, chat_id, text, message_thread_id=None, **kw):
        self.sent.append({"chat_id": chat_id, "text": text,
                          "message_thread_id": message_thread_id, **kw})
        return SimpleNamespace(message_id=len(self.sent))

    async def send_chat_action(self, chat_id, action, **kw):
        if action == "typing":
            self.typing += 1

    async def send_document(self, chat_id, document, message_thread_id=None, **kw):
        self.sent.append({"chat_id": chat_id, "document": document})
        return SimpleNamespace(message_id=len(self.sent))


def test_wake_defers_behind_an_active_turn_then_runs_as_its_own():
    """ctx.wake / pump.wake must NOT steer a running turn. A reminder firing while
    the user has a turn in flight waits, then runs as its OWN turn afterwards."""
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        pump = ChatPump(pool, rend, RecordingBot())

        # user turn A is streaming
        pump.submit(_item(1, "A", apply_welcome=False))
        await _until(lambda: rend.started == [0] and len(pool.sent) == 1)

        # a reminder fires mid-turn
        pump.wake(1, "REMINDER")
        await asyncio.sleep(0.02)
        # it must NOT have been delivered into the live turn (no steer)
        assert len(pool.sent) == 1, "deferred wake was steered mid-turn"
        assert rend.started == [0]

        # finish turn A → the reminder now runs as its OWN (second) turn
        rend._ev(0).set()
        await _until(lambda: rend.started == [0, 1] and len(pool.sent) == 2)
        assert "REMINDER" in pool.sent[1][1]
        rend._ev(1).set()
        await pump.shutdown()
    asyncio.run(run())


def test_wake_on_idle_runs_immediately():
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        pump = ChatPump(pool, rend, RecordingBot())
        pump.wake(1, "PING")
        await _until(lambda: rend.started == [0] and pool.sent and pool.sent[0][1] == "PING")
        rend._ev(0).set()
        await pump.shutdown()
    asyncio.run(run())


def test_wake_without_bot_noops():
    async def run():
        pool, rend = FakePool(), FakeRenderer()
        pump = ChatPump(pool, rend)  # no bot
        pump.wake(1, "PING")         # must not raise
        await asyncio.sleep(0.01)
        assert rend.started == [] and pool.sent == []
    asyncio.run(run())


def test_outbound_anchor_sends_via_bot():
    async def run():
        bot = RecordingBot()
        a = OutboundAnchor(bot, chat_id=7, thread_id=42)
        assert a.chat.id == 7 and a.is_topic_message is False
        await a.answer("hello", parse_mode="HTML")
        assert bot.sent[0] == {"chat_id": 7, "text": "hello",
                               "message_thread_id": 42, "parse_mode": "HTML"}
    asyncio.run(run())


def test_ctx_wake_calls_wake_fn_and_noops_without():
    async def run():
        calls = []
        ctx = ToolContext(bot=None, chat_id=5, wake_fn=lambda cid, txt: calls.append((cid, txt)))
        await ctx.wake("ping")
        assert calls == [(5, "ping")]
        # no wake_fn wired -> silently no-op
        await ToolContext(bot=None, chat_id=5).wake("x")
    asyncio.run(run())


def test_keep_typing_pings_repeatedly_and_pauses_when_awaiting_user(monkeypatch):
    async def run():
        import jaato_client_telegram.chat_pump as cp
        monkeypatch.setattr(cp, "_TYPING_INTERVAL", 0.01)
        pool, rend = FakePool(), FakeRenderer()
        pump = ChatPump(pool, rend, RecordingBot())
        bot = RecordingBot()
        msg = SimpleNamespace(chat=SimpleNamespace(id=1), message_thread_id=None, bot=bot)
        item = PumpItem(chat_id=1, message=msg, text="x")

        t = asyncio.create_task(pump._keep_typing(item))
        await asyncio.sleep(0.06)
        assert bot.typing >= 2                     # keeps the indicator alive

        rend.awaiting = True                        # bot is now waiting on the user
        paused_at = bot.typing
        await asyncio.sleep(0.06)
        assert bot.typing == paused_at              # paused while awaiting user

        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    asyncio.run(run())


if __name__ == "__main__":
    import sys

    import pytest
    sys.exit(pytest.main([__file__, "-q"]))


def test_set_status_edits_one_message_in_place():
    """The bootstrap status: the first cue CREATES a message; every later cue EDITS
    that same message (one updating line, not a stack of one-shot notices)."""
    async def run():
        pump = ChatPump(FakePool(), FakeRenderer())
        edits: list[str] = []
        created: list[str] = []

        class Status:
            async def edit_text(self, text, parse_mode=None):
                edits.append(text)

        async def notify(text, parse_mode=None):
            created.append(text)
            return Status()

        s1 = await pump._set_status(notify, None, "Connecting")
        assert created == ["Connecting"] and isinstance(s1, Status)  # created once
        s2 = await pump._set_status(notify, s1, "Resuming")
        assert s2 is s1                       # SAME message reused
        assert edits == ["Resuming"]          # edited in place
        assert created == ["Connecting"]      # no second message sent

    asyncio.run(run())
