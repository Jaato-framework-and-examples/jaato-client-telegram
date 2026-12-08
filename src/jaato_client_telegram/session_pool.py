"""Session pool for managing per-user jaato sessions via the SDK facade WS client.

Each Telegram user (chat_id) gets its own ``WSRecoveryClient`` (a recoverable
WebSocket connection) and one jaato session on the server. This matches the
server's 1-client-1-session model and avoids the multi-tenancy routing issues of
a single shared connection.

The client is the SDK's facade WS client (``jaato_sdk.WSRecoveryClient``): it
owns the connect/handshake (which sends our presentation context + workspace +
client config), auto-reconnect, host-tool dispatch (``register_client_tools`` with
a ``handler`` per tool), and the typed event stream (``events()``). This module
keeps only the per-chat orchestration: connect, set_workspace, re-attach-or-create,
and the public surface the handlers/renderer call.
"""

import asyncio
import logging
import ssl
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from jaato_sdk import ConnectionState, WSRecoveryClient
from jaato_sdk.events import ClientType, EventType
from jaato_sdk.plugins.model_provider.types import UNTRUSTED_OPEN

from jaato_client_telegram.chat_session_store import ChatSessionStore
from jaato_client_telegram.curator import raw_memory_count, run_curator
from jaato_client_telegram.enrichment import Observer
from jaato_client_telegram.host_tool_loader import (
    USER_INSTALLED_TAG,
    load_all_tools,
    load_tool_file,
    make_executor,
    mark_user_installed,
    tools_venv_site_packages,
    validate_name,
)
from jaato_client_telegram.host_tools import (
    TOOL_SCHEMAS,
    create_tool_executors,
    make_service_manifest_executor,
)
from jaato_client_telegram.request_attribution import (
    PROTOCOL_FLOOR,
    PersonRequests,
    new_request_id,
)
from jaato_client_telegram.thread_bot import ThreadAwareBot
from jaato_client_telegram.thread_store import ChatThreadStore
from jaato_client_telegram.welcome_store import WelcomeStore

if TYPE_CHECKING:
    from aiogram import Bot

    from jaato_client_telegram.config import FileSharingConfig, JaatoWSConfig


logger = logging.getLogger(__name__)

# The FIRST event of a daemon-driven wake turn is the source="user" echo, wrapped
# as untrusted content tagged with the wake source. Match the EXPORTED open marker
# (exotic Unicode — never hand-type ⟦) plus the " source=wake:" discriminator: other
# untrusted content (web_fetch/MCP/…) reuses the same open marker with
# source=<toolname>, so the "wake:" scope is what makes this a wake, and it spans
# every wake subsource (wake:github-pr, wake:cron, …). Server wraps via
# wrap_untrusted_content(text, source=f"wake:{source}") (session_manager.py).
_WAKE_ECHO_PREFIX = f"{UNTRUSTED_OPEN} source=wake:"

# How long a re-attach may take to be answered. Restoring a session the daemon
# has unloaded spawns its runner first, so this matches the SDK's own default
# for create_session (60 s), the other call that waits on a runner.
_ATTACH_TIMEOUT_S = 60.0


def _is_wake_echo(ev: object) -> bool:
    """True for the user-echo that opens a daemon-driven wake turn — the mode-flip
    trigger. It precedes any source=model output, so catching it renders the whole
    turn. Duck-typed: only AGENT_OUTPUT events carry source + text."""
    text = getattr(ev, "text", None)
    return (
        getattr(ev, "source", None) == "user"
        and isinstance(text, str)
        and text.startswith(_WAKE_ECHO_PREFIX)
    )


@dataclass
class SessionMetadata:
    session_id: str
    created_at: datetime
    last_activity: datetime
    client: WSRecoveryClient
    # The reference-enrichment Observer for this chat (searches behind stored
    # memories). None when the workspace is unset (enrichment needs a place to
    # write the catalogue). Drained on teardown so in-flight searches finish.
    observer: "Observer | None" = None


def create_telegram_presentation_context() -> dict:
    """Display capabilities sent to the server (via the client's ``presentation=``
    override) so the model adapts its output to Telegram. A plain dict is accepted
    verbatim by the SDK client."""
    return {
        "content_width": 45,
        "content_height": None,
        "supports_markdown": True,
        "supports_tables": False,
        "supports_code_blocks": True,
        "supports_images": True,
        "supports_rich_text": True,
        "supports_unicode": True,
        "supports_mermaid": False,
        "supports_expandable_content": True,
        "client_type": "chat",
    }


class SessionPool:
    """Manages per-user sessions, each with its own recoverable WS client."""

    def __init__(
        self,
        ws_config: "JaatoWSConfig",
        bot: "Bot | None" = None,
        file_config: "FileSharingConfig | None" = None,
        max_concurrent: int = 50,
        session_store_path: str = "",
    ) -> None:
        self._ws_config = ws_config
        self._bot = bot
        self._file_config = file_config
        self._max_concurrent = max_concurrent
        self._sessions: dict[int, SessionMetadata] = {}
        self._lock = asyncio.Lock()
        # Per-chat count of WS connection losses (CONNECTED -> RECONNECTING). The
        # renderer reads this to tell a mid-turn reconnect (turn lost — re-send)
        # apart from a cold-start revive (legit slow bootstrap — wait it out).
        # Monotonic; the renderer compares against a per-turn baseline.
        self._reconnects: dict[int, int] = {}
        # The request ids of the messages each chat's PERSON sent (#54). The
        # renderer shows an error in the chat only when it answers one of these.
        self.person_requests = PersonRequests()
        # The single in-flight memory-curator drain, if any (curate_memories_bg).
        # One at a time; the idle sweep skips while it runs.
        self._curator_task: "asyncio.Task | None" = None
        # Persistent chat_id -> session_id map for re-attachment across restarts.
        # None when unconfigured (re-attachment disabled — sessions are per-process).
        self._session_store = ChatSessionStore(session_store_path) if session_store_path else None
        # Per-BOT cascade id: every session this bot creates shares it, so ONE
        # persistent cascade-observer (WakeObserver) hears SessionWokenEvent for all
        # of them (the review-wake render/act layer — docs/design/pr-review-feedback-
        # loop.md). Persisted next to the session store so it's STABLE across restarts
        # (else a restart's new cid wouldn't observe pre-restart sessions). Only when
        # re-attachment is enabled — cross-restart wake needs persistent sessions;
        # None ⇒ standalone sessions, no observer.
        self._bot_cid = self._load_or_create_bot_cid(session_store_path) if session_store_path else None
        # Per-chat Telegram thread continuity: the bot follows the user's thread
        # and host-tool sends stay in it (see thread_store / ThreadAwareBot).
        # Persisted next to the session store; in-memory when that's unconfigured.
        thread_store_path = (
            str(Path(session_store_path).with_name("chat_threads.json"))
            if session_store_path else ""
        )
        self._thread_store = ChatThreadStore(thread_store_path)
        # One-time first-contact welcome tracking (persisted next to the session
        # store; in-memory when that's unconfigured, i.e. re-welcomes per process).
        welcome_store_path = (
            str(Path(session_store_path).with_name("welcomed_chats.json"))
            if session_store_path else ""
        )
        self._welcome_store = WelcomeStore(welcome_store_path)
        # The per-chat pump, injected after construction (it wraps this pool +
        # the renderer). Host tools reach its wake() via ctx.wake — so a tool can
        # make the model act on an event even after the session went idle.
        self._pump = None
        # The renderer, injected after construction (built after the pool in
        # bot.py). The per-session wake watcher uses it to render a daemon-driven
        # wake turn. Unset ⇒ no wake watcher (feature off).
        self._renderer = None
        # One long-lived "wake watcher" task per chat: a SECOND events() subscriber
        # that stays subscribed for the whole client lifetime and, on the wake
        # user-echo (⟦UNTRUSTED-EXTERNAL-CONTENT source=wake:…⟧), mode-flips the SAME
        # iterator into the renderer. It must be subscribed BEFORE attach_session so
        # the daemon's drive_pending_wake output (which has NO zero-subscriber buffer
        # on the recovery client) can't be dropped. See docs/design/pr-review-
        # feedback-loop.md ("the render/act layer").
        self._watchers: dict[int, asyncio.Task] = {}
        # Whether the most recent get_or_create_session for a chat RE-ATTACHED to
        # a persisted session (vs created fresh / reused in-memory) — so the
        # handler can show a "Resumed" cue. Read via took_reattach().
        self._last_reattach: dict[int, bool] = {}
        if self._ws_config.keycloak_client_id:
            # The facade WS client authenticates with a static token= (query/Bearer),
            # not the Keycloak client-credentials JWT flow the old transport did.
            # Fail loud rather than silently connect anonymously.
            raise RuntimeError(
                "Keycloak auth (keycloak_client_id) is not supported on the facade "
                "WS client; use jaato_ws.secret_token, or leave both empty for an "
                "anonymous (local/VPN) connection."
            )
        if self._session_store:
            logger.info("Session re-attachment enabled (store=%s)", session_store_path)
        self._wire_tools_venv()

    @staticmethod
    def _load_or_create_bot_cid(session_store_path: str) -> str:
        """Load the stable per-bot cascade id from disk (next to the session store),
        or generate + persist one on first run. Stable across restarts so the
        WakeObserver's registration + all created sessions share one cid."""
        path = Path(session_store_path).with_name("bot_wake_cid")
        try:
            cid = path.read_text(encoding="utf-8").strip()
            if cid:
                return cid
        except OSError:
            pass
        cid = f"bot-{uuid.uuid4()}"
        try:
            path.write_text(cid, encoding="utf-8")
        except OSError:
            logger.warning("could not persist bot cascade id at %s — using in-memory", path)
        return cid

    @property
    def bot_cid(self) -> "str | None":
        """The per-bot cascade id the WakeObserver observes; None if unconfigured."""
        return self._bot_cid

    def chat_for_session(self, session_id: str) -> "int | None":
        """Reverse of chat_id -> session_id: which chat owns this session (in-memory
        first, then the persistent store). Used by the WakeObserver to route a
        SessionWokenEvent(session_id) back to the chat it should re-attach."""
        for cid, meta in self._sessions.items():
            if meta.session_id == session_id:
                return cid
        if self._session_store:
            return self._session_store.chat_for(session_id)
        return None

    def set_bot(self, bot: "Bot", file_config: "FileSharingConfig | None" = None) -> None:
        self._bot = bot
        self._file_config = file_config

    def set_pump(self, pump) -> None:
        """Wire the per-chat pump (built after the pool in bot.py). Enables
        ctx.wake() for host tools — a tool can submit an event turn that resumes
        an idle session. Unset ⇒ ctx.wake() no-ops."""
        self._pump = pump

    def set_renderer(self, renderer) -> None:
        """Wire the renderer (built after the pool in bot.py). Enables the per-
        session wake watcher to render a daemon-driven wake turn. Unset ⇒ no wake
        watcher is started (the review-wake render/act layer is off)."""
        self._renderer = renderer

    async def run_host_tool_startup(self) -> None:
        """Call each installed host tool's optional ``on_startup(wake)`` hook once
        at bot boot, so a tool can re-arm background work a restart dropped (e.g.
        the reminder tool re-schedules persisted reminders — its in-memory timers
        die on restart, the JSON schedule survives). ``wake`` is ``pump.wake``,
        i.e. ``wake(chat_id, text)``. Needs the pump wired + host tools enabled."""
        tools_dir = self._host_tools_dir()
        if tools_dir is None or self._pump is None:
            return
        for name, t in load_all_tools(tools_dir).items():
            # execute.__globals__ IS the tool module's namespace (kept alive by
            # the execute reference), so on_startup is reachable without reloading.
            hook = t["execute"].__globals__.get("on_startup")
            if hook is None:
                continue
            try:
                await hook(self._pump.wake)
                logger.info("host tool %r on_startup ran", name)
            except Exception:
                logger.exception("host tool %r on_startup failed", name)

    def claim_first_contact(self, chat_id: int) -> bool:
        """True (once ever per chat) if this is the chat's first contact — the
        caller should then send the one-time model-generated welcome. False on
        every later message. Persisted so it survives restarts."""
        return self._welcome_store.claim_first_contact(chat_id)

    def took_reattach(self, chat_id: int) -> bool:
        """True if the most recent get_or_create_session for this chat RE-ATTACHED
        to a persisted session (vs created fresh / reused in-memory)."""
        return self._last_reattach.get(chat_id, False)

    def _build_ssl_context(self) -> ssl.SSLContext | None:
        """SSLContext for wss:// — passed to the client's ``ssl=`` (which forwards
        it to websockets.connect). None for plain ws:// or when TLS is disabled."""
        tls = self._ws_config.tls
        if not tls or not tls.enabled:
            return None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if tls.ca_cert_path:
            ctx.load_verify_locations(tls.ca_cert_path)
        else:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        if tls.cert_path and tls.key_path:
            ctx.load_cert_chain(tls.cert_path, tls.key_path)
        return ctx

    def _make_client(self, chat_id: "int | None" = None) -> WSRecoveryClient:
        workspace = self._ws_config.workspace

        # Only per-chat clients track reconnects (for mid-turn re-send). The
        # bot-wide WakeObserver also builds a client via this method with no
        # chat_id — it has no turn to re-send, so no callback.
        on_status = None
        if chat_id is not None:

            def _on_status(status: object, cid: int = chat_id) -> None:
                # A CONNECTED -> RECONNECTING transition means the WS dropped. Count
                # it so the renderer knows a turn in flight on this chat may have
                # been lost (server discards the in-flight turn on reattach) and can
                # re-send it, instead of waiting out the cold-revive cap. Best-effort.
                if getattr(status, "state", None) == ConnectionState.RECONNECTING:
                    self._reconnects[cid] = self._reconnects.get(cid, 0) + 1

            on_status = _on_status

        # config_root wires the daemon's framework-config search (profiles, agents,
        # file_edit backup dir); working_dir/workspace_path gates the runner-tier
        # sandbox root. Both ride the client's connect-time ClientConfigRequest.
        return WSRecoveryClient(
            self._ws_config.url,
            token=self._ws_config.secret_token or None,
            client_type=ClientType.CHAT,
            ssl=self._build_ssl_context(),
            workspace_path=workspace or None,
            config_root=(workspace.rstrip("/") + "/.jaato") if workspace else None,
            presentation=create_telegram_presentation_context(),
            on_status_change=on_status,
            # A daemon below 1.68 does not say which request an error answers, so
            # the renderer could show none of them (#54): refuse it at connect,
            # by name, rather than hide every error.
            min_protocol_version=PROTOCOL_FLOOR,
        )

    def reconnect_count(self, chat_id: int) -> int:
        """How many times this chat's WS has dropped (CONNECTED -> RECONNECTING).
        Monotonic per process. The renderer captures it at turn start and compares,
        to detect a mid-turn reconnect (see stream_response)."""
        return self._reconnects.get(chat_id, 0)

    def _internal_conn(self) -> dict:
        """Dial params for the bot's headless INTERNAL sub-sessions — the
        enrichment judge and the memory curator. Same daemon/workspace as the chat
        client, but ``client_type=API`` and a SEPARATE ``config_root``.

        ``client_type=API`` (not CHAT): the server STRIPS ``signal_completion``
        from root sessions of a CHAT/WEB/TERMINAL client, so the judge (which has a
        completion schema) must be API — a headless, programmatic identity. The
        curator has no schema but shares the same dial for the same isolation.

        ``config_root`` points at ``<workspace>/.jaato-judge`` — a self-contained
        tree (profiles/, completion_schemas/, scripts/processors/, agents/) OUTSIDE
        the bot's ``.jaato/``. Deliberate: the chat session's ``subagent`` plugin
        auto-discovers spawnable profiles from the bot's config_root
        (``.jaato/profiles/``), so keeping ``judge`` + ``curator`` here (not there)
        stops the model being offered them as subagents. Each internal session
        still resolves its own profile from this root, while ``workspace_path`` (the
        bot's workspace) gives its memory plugin the bot's own ``.jaato/memories``.
        Passed to ``WSRecoveryClient.session(**conn, profile=..., agent=..., ...)``
        in enrichment._judge and curator.run_curator, and to the session-less
        client of ``invoke_plugin_tool_command`` -- so a host tool's plugin-tool
        profile (e.g. ``github_ci``, holding a credential) lives here too."""
        workspace = self._ws_config.workspace
        return dict(
            url=self._ws_config.url,
            token=self._ws_config.secret_token or None,
            client_type=ClientType.API,
            ssl=self._build_ssl_context(),
            workspace_path=workspace or None,
            config_root=(workspace.rstrip("/") + "/.jaato-judge") if workspace else None,
        )

    async def _attach_existing(self, client: WSRecoveryClient, session_id: str) -> bool:
        """Attach to ``session_id``; ``False`` only if the daemon says it does not exist.

        Asks the daemon about THIS session instead of listing every session it
        knows: ``session.list`` spans every workspace on the daemon (other
        accounts' too) and outgrew the client's 1 MiB WebSocket frame limit,
        which closed the connection and failed every chat.

        ``attach_session`` is fire-and-forget; the daemon answers with events
        (server ``SessionManager.attach_session``): a ``SessionInfoEvent`` for
        the session when attached, or ``ErrorEvent(SessionError, "Session not
        found: <id>")`` when neither memory nor disk has it -- the one answer
        that means "create a new one". Any other error naming the session
        (e.g. "is being unloaded; please retry") is raised, never read as
        "gone": a fresh session would silently drop the conversation.
        Subscribed BEFORE the attach is sent, so the answer cannot be missed.
        """
        loop = asyncio.get_running_loop()
        outcome: asyncio.Future = loop.create_future()
        not_found = f"Session not found: {session_id}"

        def _on_info(event) -> None:
            if event.session_id == session_id and not outcome.done():
                outcome.set_result(True)

        def _on_error(event) -> None:
            if outcome.done() or session_id not in event.error:
                return
            if event.error_type == "SessionError" and event.error == not_found:
                outcome.set_result(False)
            else:
                outcome.set_exception(RuntimeError(f"{event.error_type}: {event.error}"))

        unsubs = [client.subscribe(EventType.SESSION_INFO, _on_info),
                  client.subscribe(EventType.ERROR, _on_error)]
        try:
            await client.attach_session(session_id)
            return await asyncio.wait_for(outcome, timeout=_ATTACH_TIMEOUT_S)
        finally:
            for unsub in unsubs:
                unsub()

    async def bind_wake_command(
        self, chat_id: int, wake_ref: str, trust_keys: list,
    ) -> dict:
        """Register a wake binding (``session.bind_wake``) for this chat's session
        and return ``{outcome, expires_at, detail, endpoint}``. Owner-guarded upsert
        on the daemon: binds ``wake_ref`` -> THIS session with ``trust_keys`` (PEM
        public keys), so an external signer can later wake the session by presenting
        ``wake_ref`` + a signature. Backs ``ToolContext.bind_wake``."""
        return await self._wake_binding(chat_id, wake_ref, trust_keys)

    async def unbind_wake_command(self, chat_id: int, wake_ref: str) -> dict:
        """Remove a wake binding (``session.unbind_wake``, owner-guarded). Backs
        ``ToolContext.unbind_wake``."""
        return await self._wake_binding(chat_id, wake_ref, None)

    async def _wake_binding(
        self, chat_id: int, wake_ref: str, trust_keys: "list | None",
    ) -> dict:
        """Bind (``trust_keys`` given) or unbind (``None``) via the SDK's TYPED
        ``client.bind_wake``/``unbind_wake`` (jaato-sdk #525), which subscribe-before-
        send and await the ``wake_ref``-filtered ``WakeBindResultEvent`` internally —
        no hand-wired ``subscribe_once`` + future correlation here."""
        meta = self._sessions.get(chat_id)
        if meta is None or not (meta.client.is_connected or meta.client.is_reconnecting):
            return {"outcome": "no_session", "detail": "no live session for this chat"}
        try:
            if trust_keys is None:
                event = await meta.client.unbind_wake(wake_ref)
            else:
                event = await meta.client.bind_wake(wake_ref, trust_keys)
        except asyncio.TimeoutError:
            return {"outcome": "timeout",
                    "detail": f"no WakeBindResult for {wake_ref!r} in time"}
        return {
            "outcome": getattr(event, "outcome", "") or "",
            "expires_at": getattr(event, "expires_at", 0.0),
            "detail": getattr(event, "detail", "") or "",
            # The daemon reports its own public wake endpoint (from wake.json) so the
            # caller (share_tool) can advertise it — the URL is never bot-configured.
            "endpoint": getattr(event, "endpoint", "") or "",
        }

    def _make_plugin_tool_client(self) -> WSRecoveryClient:
        """A session-less client for ONE plugin tool call (see
        ``invoke_plugin_tool_command``), on the internal dial."""
        return WSRecoveryClient(**self._internal_conn())

    async def invoke_plugin_tool_command(
        self,
        plugin: str,
        tool: str,
        args: "dict | None" = None,
        *,
        profile: str = "",
        plugin_configs: "dict | None" = None,
        on_permission: "Callable[[Any], Any] | None" = None,
        timeout: float = 300.0,
    ) -> dict:
        """Run ONE framework plugin tool with no session and no model turn
        (``invoke_plugin_tool``, protocol 1.37, jaato #1606) and return
        ``{ok, category, error, success, result}``. Backs
        ``ToolContext.invoke_plugin_tool``.

        This is how a host tool reaches daemon-resolved credentials: the daemon
        resolves ``pass://`` / ``vault://`` in the profile before the runner starts,
        so the secret never enters this (unprivileged) bot process — the call's
        result comes back secret-redacted.

        Dials a SHORT-LIVED, session-less client per call rather than reusing the
        chat's: (1) the chat's client may be gone (idle detach) while a host tool's
        background task is still running; (2) on the chat's client, the call's
        permission ASK would also reach the chat's renderer, which would show its
        own card and answer it a second time.

        Dialled like the internal sessions (``_internal_conn``): same workspace,
        but the ISOLATED ``.jaato-judge`` config_root, so ``profile`` names a
        profile under ``<workspace>/.jaato-judge/profiles/`` (e.g. ``github_ci``).
        A credential-holding profile must not live in the bot's ``.jaato/``: the
        chat's ``subagent`` plugin offers every profile there to the model.

        Never raises: a daemon below ``MIN_PLUGIN_TOOL_PROTOCOL`` (the SDK refuses
        it rather than send a verb the daemon would silently drop), a failed dial,
        or a timeout come back as ``ok=False`` with a ``category`` naming why."""
        client = self._make_plugin_tool_client()
        if not hasattr(client, "invoke_plugin_tool"):
            return {"ok": False, "category": "unsupported_sdk", "success": False,
                    "result": None,
                    "error": "invoke_plugin_tool: the installed jaato-sdk is too old "
                             "(needs >= 0.30.0rc7). Upgrade jaato-sdk."}
        try:
            if not await client.connect():
                return {"ok": False, "category": "not_connected", "success": False,
                        "result": None,
                        "error": f"invoke_plugin_tool: could not connect to "
                                 f"{self._ws_config.url}"}
            event = await client.invoke_plugin_tool(
                plugin, tool, args or {}, profile=profile,
                plugin_configs=plugin_configs, on_permission=on_permission,
                timeout=timeout,
            )
        except ValueError as e:
            # The SDK's protocol floor (MIN_PLUGIN_TOOL_PROTOCOL): a clear refusal,
            # never a request the daemon would ignore while the caller waits.
            return {"ok": False, "category": "unsupported_protocol", "success": False,
                    "result": None, "error": str(e)}
        except asyncio.TimeoutError:
            return {"ok": False, "category": "timeout", "success": False, "result": None,
                    "error": f"invoke_plugin_tool: no answer for {plugin}.{tool} "
                             f"within {timeout:.0f}s"}
        except Exception as e:  # noqa: BLE001 — refused / connection lost
            logger.warning("invoke_plugin_tool(%s.%s) failed: %s", plugin, tool, e)
            return {"ok": False, "category": "not_connected", "success": False,
                    "result": None, "error": f"invoke_plugin_tool: {e}"}
        finally:
            try:
                await client.close()
            except Exception:
                logger.debug("close of plugin-tool client failed", exc_info=True)
        return {
            "ok": bool(getattr(event, "ok", False)),
            "category": getattr(event, "category", "") or "",
            "error": getattr(event, "error", "") or "",
            "success": bool(getattr(event, "success", False)),
            "result": getattr(event, "result", None),
        }

    async def get_or_create_session(self, chat_id: int) -> str:
        async with self._lock:
            if chat_id in self._sessions:
                meta = self._sessions[chat_id]
                # Reuse the cached client unless it has fully given up. The
                # recovery client reconnects transient WS drops on its own
                # (is_reconnecting), so we keep it rather than throwing away a
                # warm session; only a closed/failed client is recreated.
                if meta.client.is_connected or meta.client.is_reconnecting:
                    meta.last_activity = datetime.now()
                    self._last_reattach[chat_id] = False
                    return meta.session_id
                logger.info(
                    "chat_id %d: cached client for session %s is down — recreating",
                    chat_id, meta.session_id,
                )
                self._sessions.pop(chat_id, None)
                await self._stop_wake_watcher(chat_id)
                if meta.observer is not None:
                    try:
                        await meta.observer.drain()
                    except Exception:
                        logger.debug("enrichment drain failed for dead client",
                                     exc_info=True)
                try:
                    await meta.client.disconnect()
                except Exception:
                    logger.debug("disconnect of dead client failed", exc_info=True)

            if len(self._sessions) >= self._max_concurrent:
                await self._evict_oldest()

            try:
                client = self._make_client(chat_id)
                if not await client.connect():
                    raise RuntimeError("WSRecoveryClient.connect() returned False")
                logger.info("Connected facade WS client for chat_id %d", chat_id)

                # Memory curation is NOT wired here anymore. It used to promote
                # every raw memory to validated on each store_memory (a blunt
                # promote-all); it is replaced by the LLM curator that judges the
                # raw queue on idle-detach (curate_memories_bg / curator.py) —
                # validate/dismiss/fix, not promote-all.

                # Reference enrichment: a successful memory-write signal kicks off
                # a background search (tags -> DuckDuckGo -> judge -> references
                # catalogue), so a topic the user stores today is offered back by
                # the model when the conversation brushes it again. Its START/END
                # subscriptions ride the same registry (survive reconnects); its
                # in-flight tasks are drained on teardown. Gated on the workspace,
                # like curation — enrichment needs a place to write the catalogue.
                observer: Observer | None = None
                if self._ws_config.workspace:
                    observer = Observer(
                        self._internal_conn(), Path(self._ws_config.workspace)
                    )
                    observer.attach(client)

                # No manual set_workspace: the client's _handshake already sends a
                # set_workspace CommandRequest (from workspace_path) AND the
                # ClientConfigRequest on connect — and re-sends both on every
                # reconnect — so workspace-local profile/agent discovery
                # (.jaato/profiles, .jaato/agents) is wired without us.

                # Assemble host tools (static + user-installed dynamic) and register
                # them BEFORE create/attach so the schemas ride the bootstrap into
                # the runner-tier model (server PR #349/#350). Each entry carries a
                # "handler" the client dispatches on tool.execute_request.
                client_tools: list[dict] | None = None
                if self._bot and self._file_config:
                    client_tools = self._assemble_host_tools(chat_id)
                    await client.register_client_tools(client_tools)
                    logger.info(
                        "Registered %d host tools for chat_id %d", len(client_tools), chat_id,
                    )

                # Start the long-lived wake watcher NOW — BEFORE attach/create. The
                # daemon can drive_pending_wake the instant it processes attach, and
                # that turn's output has NO zero-subscriber buffer on the recovery
                # client (recovery.py::_fanout), so a subscriber that isn't live yet
                # loses it. open_event_stream() subscribes synchronously, so opening it
                # before attach IS the subscribed-before-attach ordering guarantee.
                self._start_wake_watcher(chat_id, client)

                # Re-attach to this chat's persisted session if the daemon still
                # has it (in memory or on disk, so it survives a daemon restart);
                # create a fresh one only when the daemon says it is not found.
                session_id: str | None = None
                if self._session_store:
                    persisted = self._session_store.get(chat_id)
                    if persisted:
                        if await self._attach_existing(client, persisted):
                            session_id = persisted
                            self._last_reattach[chat_id] = True
                            logger.info("Re-attached chat_id %d to session %s", chat_id, session_id)
                        else:
                            logger.info(
                                "Persisted session %s for chat_id %d is gone; creating new",
                                persisted, chat_id,
                            )

                if session_id is None:
                    session_id = await client.create_session(
                        profile=self._ws_config.profile or None,
                        agent=self._ws_config.agent or None,
                        # Tag every session with the per-bot cascade id so the
                        # WakeObserver can observe them all via one registration.
                        cascade_driver_id=self._bot_cid,
                    )
                    if not session_id:
                        raise RuntimeError("create_session returned no session id")
                    if self._session_store:
                        self._session_store.set(chat_id, session_id)
                    self._last_reattach[chat_id] = False
                    logger.info("Created session %s for chat_id %d", session_id, chat_id)

                self._sessions[chat_id] = SessionMetadata(
                    session_id=session_id,
                    created_at=datetime.now(),
                    last_activity=datetime.now(),
                    client=client,
                    observer=observer,
                )
                return session_id
            except Exception as e:
                raise RuntimeError(
                    f"Failed to create session for chat_id {chat_id}: {e}"
                ) from e

    # ---- review-wake render/act layer: the long-lived per-session watcher ----

    def _start_wake_watcher(self, chat_id: int, client: WSRecoveryClient) -> None:
        """Open the chat's wake event stream and spawn its watcher. Called BEFORE
        attach: ``open_event_stream()`` subscribes SYNCHRONOUSLY (the fan-out queue is
        registered before it returns — jaato-sdk #524), so the daemon's drive on the
        imminent attach can't fan out to no subscriber (the recovery client has NO
        zero-subscriber buffer). No barrier / scheduling reasoning needed. No-op when
        the renderer/bot aren't wired (feature off) or a live watcher already exists."""
        if self._renderer is None or self._bot is None:
            return
        existing = self._watchers.get(chat_id)
        if existing is not None and not existing.done():
            return  # already watching this chat's (still-live) client
        stream = client.open_event_stream()  # eager subscribe — provably before attach
        logger.info("wake stream opened + subscribed for chat %d (before attach)", chat_id)
        self._watchers[chat_id] = asyncio.create_task(
            self._wake_watcher(chat_id, stream)
        )

    async def _stop_wake_watcher(self, chat_id: int) -> None:
        """Cancel + drop the chat's wake watcher (client recreate / shutdown)."""
        task = self._watchers.pop(chat_id, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 — teardown
                pass

    async def _wake_watcher(self, chat_id: int, stream) -> None:
        """One long-lived event stream for a chat's session (subscribed eagerly at
        ``open_event_stream()``). On the wake user-echo it flips the SAME stream into
        the renderer (so the daemon-driven wake turn renders to Telegram), then resumes
        watching. Non-wake events (ordinary user turns, which the pump renders on its
        OWN subscription) are read and discarded here. ONE iterator is detector AND
        renderer — a fresh post-detection subscription would (no zero-subscriber
        buffer) miss the source=model output already delivered here."""
        try:
            async for ev in stream:
                if _is_wake_echo(ev):
                    await self._render_wake_turn(chat_id, stream)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 — a fault here must not wedge the pool
            logger.exception("wake watcher for chat %d faulted", chat_id)
        finally:
            try:
                await stream.aclose()  # unsubscribe (idempotent)
            except Exception:  # noqa: BLE001 — best-effort teardown
                pass

    async def _render_wake_turn(self, chat_id: int, stream) -> None:
        """Render a daemon-driven wake turn on the SAME stream that saw the marker.
        No inbound Telegram message ⇒ an OutboundAnchor (sends via bot.send_message,
        so it still funnels through the outbound rate limiter). stream_response
        consumes source=model…AGENT_COMPLETED from ``stream`` and returns (break, not
        close), leaving the watcher to resume on the next event."""
        from jaato_client_telegram.chat_pump import OutboundAnchor

        anchor = OutboundAnchor(self._bot, chat_id, self._thread_store.current(chat_id))
        try:
            await self._renderer.stream_response(
                initial_message=anchor,
                event_stream=stream,
                thread_id_getter=lambda cid=chat_id: self._thread_store.current(cid),
                # A daemon-driven wake answers nothing the person sent: its errors
                # are logged unless session-fatal (#54).
                person_requests=self.person_requests,
            )
        except Exception:  # noqa: BLE001 — a render fault must not kill the watcher
            logger.exception("wake render for chat %d failed", chat_id)

    def _wire_tools_venv(self) -> None:
        """Prepend the per-workspace tools venv's site-packages to this process's
        sys.path, so an in-process host tool can import a dependency the confined
        runner installed there (notebook/cli/shell `pip install` → workspace venv).

        No-op when `host_tools_venv` is unconfigured. The path is added even if it
        doesn't exist yet (the runner creates the venv on first install) so a
        later install resolves without a bot restart — Python skips absent
        sys.path entries at import time, and load_all_tools invalidate_caches()es
        before each (re)load. Idempotent."""
        venv = self._ws_config.host_tools_venv
        if not venv:
            return
        sp = str(tools_venv_site_packages(Path(venv).expanduser()))
        if sp not in sys.path:
            sys.path.insert(0, sp)
        logger.info(
            "Dynamic-tool deps venv wired on sys.path: %s (exists=%s)",
            sp, Path(sp).is_dir(),
        )

    def _host_tools_dir(self) -> Path | None:
        """Bot-owned install dir for dynamic host tools — OUTSIDE the workspace so
        the AppArmor-confined runner cannot write or tamper with installed code.
        None when host_tools_dir is unconfigured (the feature is disabled)."""
        d = self._ws_config.host_tools_dir
        return Path(d).expanduser() if d else None

    def _assemble_host_tools(self, chat_id: int) -> list[dict]:
        """client_tools for register_client_tools: static tools (send_to_telegram,
        show_image, register_tool, service_manifest) + any user-installed dynamic
        tools, each as ``{**schema, "handler": executor}``. Loaded fresh so a
        just-installed tool is picked up on the next registration."""
        # Wrap the bot so every host-tool send (built-in AND dynamic ctx.bot) is
        # injected with this chat's current message_thread_id at send time, keeping
        # tool messages in the same thread as the conversation. Reads the thread
        # store live, so a thread switch is reflected immediately.
        tbot = ThreadAwareBot(
            self._bot, chat_id, lambda cid=chat_id: self._thread_store.current(cid)
        )
        executors = create_tool_executors(
            tbot, chat_id, self._file_config, self._ws_config.workspace
        )
        executors["register_tool"] = self._make_register_tool_executor(chat_id)
        executors["service_manifest"] = make_service_manifest_executor(self._ws_config.workspace)

        # Registry every host tool can compose via ctx.call_tool (name -> {handler,
        # schema}). A single shared dict, FULLY populated below before any tool runs,
        # so a dynamic tool's ctx (which just captures this reference) can reach every
        # peer tool — built-in or installed — at call time.
        registry: dict[str, dict] = {}

        tools: list[dict] = []
        for schema in TOOL_SCHEMAS:
            handler = executors[schema["name"]]
            tools.append({**schema, "handler": handler})
            registry[schema["name"]] = {"handler": handler, "schema": schema}

        tools_dir = self._host_tools_dir()
        if tools_dir is not None:
            for name, t in load_all_tools(tools_dir).items():
                # Tag dynamically-installed tools so the model never mistakes them
                # for built-ins present at bootstrap (see mark_user_installed).
                schema = mark_user_installed(t["schema"])
                # Pass the pump's wake so the tool's ctx.wake() can raise an event
                # turn (e.g. a reminder) that resumes an idle session, and the
                # workspace so a tool can stage a file (e.g. install_tool writing
                # a verified draft to tool_drafts/). tool_registry lets the tool
                # compose peers via ctx.call_tool().
                wake = self._pump.wake if self._pump is not None else None
                htd = self._host_tools_dir()
                handler = make_executor(
                    t["execute"], tbot, chat_id,
                    wake=wake, workspace=self._ws_config.workspace,
                    host_tools_dir=str(htd) if htd is not None else "",
                    bind_fn=self.bind_wake_command,
                    unbind_fn=self.unbind_wake_command,
                    tool_registry=registry,
                    plugin_tool_fn=self.invoke_plugin_tool_command,
                )
                tools.append({**schema, "handler": handler})
                registry[name] = {"handler": handler, "schema": schema}
        return tools

    # --- Telegram thread continuity -----------------------------------------
    def sync_thread(self, chat_id: int, thread_id: "int | None") -> None:
        """Record the thread the user's latest message was in, so bot replies +
        host-tool sends follow it. Called by the message handlers on each turn."""
        self._thread_store.sync_inbound(chat_id, thread_id)

    def current_thread(self, chat_id: int) -> "int | None":
        """The message_thread_id the bot should currently send into for this chat."""
        return self._thread_store.current(chat_id)

    def stage_upload(self, name: str, data: bytes) -> str | None:
        """Write a user-attached file into the workspace's ``uploads/`` dir so the
        agent can read it with its file tools (any type — text or binary — with no
        context bloat). Returns the workspace-relative path (e.g.
        ``uploads/script.sh``), or ``None`` if no workspace is configured.

        The filename is reduced to its basename (it comes from Telegram / the
        user) so a crafted name cannot escape ``uploads/``. The workspace is the
        confined runner's read-write sandbox root, so files written here are
        readable by the agent at the returned relative path."""
        workspace = self._ws_config.workspace
        if not workspace:
            return None
        safe = Path(name).name
        if safe in ("", ".", ".."):
            safe = "file"
        dest_dir = Path(workspace) / "uploads"
        dest_dir.mkdir(parents=True, exist_ok=True)
        (dest_dir / safe).write_bytes(data)
        return f"uploads/{safe}"

    # --- Memory curation: the LLM curator, on idle-detach --------------------
    async def curate_memories_bg(self) -> None:
        """Run the memory curator in the background when there is a raw queue to
        judge. Called from the idle-cleanup sweep — a chat just went idle, i.e. a
        conversation ended, which is the escriba curator's "on close" boundary.

        Guards against overlap (one curator at a time) and skips when the raw
        queue is empty (no point waking an LLM). The curator (curator.py) is a
        SEPARATE headless session that validates / dismisses / fixes raw memories
        in the bot's own store; it needs no live chat client. Fire-and-forget with
        error logging — a failed curation must never disturb the chats."""
        workspace = self._ws_config.workspace
        if not workspace:
            return
        if self._curator_task is not None and not self._curator_task.done():
            logger.debug("curator: a drain is already running — skipping this sweep")
            return
        raw = await asyncio.to_thread(raw_memory_count, Path(workspace))
        if raw <= 0:
            return
        logger.info("curator: %d raw memory(ies) to judge — starting a drain", raw)
        self._curator_task = asyncio.create_task(self._run_curator())

    async def _run_curator(self) -> None:
        try:
            await run_curator(self._internal_conn())
        except Exception:  # noqa: BLE001 — curation boundary; never disturb chats
            logger.exception("curator: drain failed")

    def _make_register_tool_executor(self, chat_id: int):
        async def executor(args: dict) -> dict:
            args = args or {}
            name = args.get("name", "")
            action = args.get("action", "install")
            try:
                if action == "edit":
                    return await self.seed_tool_draft(chat_id, name)
                return await self.install_and_register_tool(chat_id, name)
            except Exception as e:  # noqa: BLE001 — tool boundary
                logger.exception("register_tool failed")
                return {"error": str(e)}
        return executor

    async def seed_tool_draft(self, chat_id: int, name: str) -> dict:
        """Copy an installed host tool's CURRENT source into the workspace draft
        area so the confined agent can read + edit it.

        The reverse of install_and_register_tool. Installed tool source lives in
        host_tools_dir, which is OUTSIDE the workspace (so the confined runner
        can't tamper with — or even see — it), which is why the agent can't
        locate it to modify. Here the UNCONFINED bot reads the trusted installed
        file and writes it to tool_drafts/<name>.py; the agent then edits that
        draft and calls register_tool(name) to install the change."""
        validate_name(name)
        tools_dir = self._host_tools_dir()
        if tools_dir is None:
            return {"error": (
                "Dynamic tools are disabled (set jaato_ws.host_tools_dir in the bot config)."
            )}
        installed = tools_dir / f"{name}.py"
        if not installed.is_file():
            return {"error": (
                f"No installed host tool named '{name}' to edit. Built-in tools "
                f"(send_to_telegram, show_image, register_tool, service_manifest) "
                f"and server-side plugins have no editable host-tool source."
            )}
        workspace = Path(self._ws_config.workspace)
        drafts = workspace / "tool_drafts"
        drafts.mkdir(parents=True, exist_ok=True)
        (drafts / f"{name}.py").write_text(installed.read_text())
        logger.info("Seeded tool_drafts/%s.py from installed source for chat %d", name, chat_id)
        return {"result": (
            f"Seeded tool_drafts/{name}.py with the CURRENT source of the "
            f"installed tool '{name}'. Its source was NOT in your workspace "
            f"before — installed tools live outside your sandbox. Read + edit "
            f"that draft, then call register_tool(name='{name}') to install your "
            f"changes (this overwrites the running tool)."
        )}

    async def install_and_register_tool(self, chat_id: int, name: str) -> dict:
        """Install a drafted tool and re-register it on the live session.

        The agent (confined runner) wrote the draft to tool_drafts/<name>.py in
        the workspace. The bot (this process — UNCONFINED) copies it into the
        bot-owned host_tools_dir, validates it by loading, and re-registers host
        tools so the runner sees it next turn. Runs only AFTER the user approves
        register_tool (auto_approve=False)."""
        validate_name(name)
        tools_dir = self._host_tools_dir()
        if tools_dir is None:
            return {"error": (
                "Dynamic tools are disabled (set jaato_ws.host_tools_dir in the bot config)."
            )}
        workspace = Path(self._ws_config.workspace)
        draft = workspace / "tool_drafts" / f"{name}.py"
        if not draft.is_file():
            return {"error": f"No draft at tool_drafts/{name}.py — write the tool there first."}

        tools_dir.mkdir(parents=True, exist_ok=True)
        target = tools_dir / f"{name}.py"
        target.write_text(draft.read_text())

        # Validate by loading (executes the module — trusted now: user-approved).
        try:
            load_tool_file(target)
        except Exception as e:  # noqa: BLE001
            target.unlink(missing_ok=True)  # roll back a bad install
            return {"error": f"Tool '{name}' is invalid and was not installed: {e}"}

        meta = self._sessions.get(chat_id)
        if meta is None:
            return {"result": (
                f"Installed '{name}' as a user-installed tool (new — not a built-in); "
                f"it will load on your next session."
            )}

        # Re-register the full set on the live session; register_client_tools
        # refreshes the daemon runtime tool list and re-glues schemas onto the
        # runner-tier model.
        await meta.client.register_client_tools(self._assemble_host_tools(chat_id))
        logger.info("Installed + registered dynamic host tool %r for chat %d", name, chat_id)
        # State the temporal fact in the result the model reads, so it does not
        # later confabulate this tool as a built-in present at session start.
        return {"result": (
            f"Installed '{name}' — a NEW tool you just created in THIS session; it "
            f"did not exist before now. It is in your tool list (tagged "
            f"'{USER_INSTALLED_TAG}'); call it on your next turn. Do not describe it "
            f"as a built-in — you created it."
        )}

    async def send_message(
        self, session_id: str, text: str, attachments: list | None = None,
        *, by_person: bool,
    ) -> str:
        """Send a user message, optionally with multimodal attachments.

        Each attachment is a dict {mime_type, data, display_name} where `data`
        is base64-encoded bytes (the canonical wire contract for user-message
        images, e.g. a photo for a vision tier). The framework ferries these to
        the runner-tier model.

        Every message carries a fresh ``request_id``, which the daemon echoes on
        the errors that answer it (protocol 1.68). ``by_person`` says whether the
        person sent it (a message, or a command they typed) or the bot did on its
        own (e.g. a reminder wake); only the person's ids are recorded, so only
        errors answering the person show in the chat (#54). Returns the id."""
        chat_id, client = self._find_chat_and_client(session_id)
        request_id = new_request_id()
        if by_person:
            self.person_requests.record(chat_id, request_id)
        logger.debug(
            "send_message chat=%s session=%s request_id=%s by_person=%s",
            chat_id, session_id, request_id, by_person,
        )
        await client.send_message(text, attachments=attachments or [], request_id=request_id)
        return request_id

    async def respond_to_permission(
        self, session_id: str, request_id: str,
        response: str, edited_arguments: dict | None = None,
    ) -> None:
        client = self._find_client(session_id)
        await client.respond_to_permission(
            request_id, response, edited_arguments=edited_arguments,
        )

    async def respond_to_clarification(
        self, session_id: str, request_id: str, answers: list[str],
        answer_attachments: dict | None = None,
    ) -> None:
        """Answer a clarification request with one string per question, in order.

        WS/chat clients receive all questions at once (ClarificationBatchRequested)
        and reply in one batch; the server feeds each answer into the channel queue
        sequentially. Single/multiple-choice answers are 1-based ordinals
        ("2", "1,3"); free-text answers are the literal text.

        ``answer_attachments`` (SDK #989) attaches media to individual answers —
        ``{1-based question index -> [attachment, ...]}``, each attachment the same
        ``{mime_type, data, display_name}`` shape as a user-message attachment. A
        voice note answering a free_text question is the motivating case (its answer
        string is then ``""`` — the utterance IS the answer)."""
        client = self._find_client(session_id)
        await client.respond_to_clarification_batch(
            request_id, answers, answer_attachments=answer_attachments or None,
        )

    async def events(self, session_id: str) -> AsyncIterator:
        return self._find_client(session_id).events()

    async def stop(self, session_id: str) -> None:
        await self._find_client(session_id).stop()

    def get_session_id(self, chat_id: int) -> str | None:
        session = self._sessions.get(chat_id)
        return session.session_id if session else None

    def _find_client(self, session_id: str) -> WSRecoveryClient:
        return self._find_chat_and_client(session_id)[1]

    def _find_chat_and_client(self, session_id: str) -> tuple[int, WSRecoveryClient]:
        for chat_id, meta in self._sessions.items():
            if meta.session_id == session_id:
                return chat_id, meta.client
        raise RuntimeError(f"No client for session_id {session_id}")

    async def remove_client(self, chat_id: int) -> None:
        async with self._lock:
            session = self._sessions.pop(chat_id, None)
            await self._stop_wake_watcher(chat_id)
            if session:
                # Let in-flight enrichment searches finish and catalogue what they
                # found BEFORE the client goes away, so a teardown does not orphan
                # their tasks. Best-effort; never blocks teardown.
                if session.observer is not None:
                    try:
                        await session.observer.drain()
                    except Exception:
                        logger.debug("enrichment drain failed for chat_id %d",
                                     chat_id, exc_info=True)
                try:
                    await session.client.disconnect()
                except Exception:
                    logger.exception("Error disconnecting client for chat_id %d", chat_id)

    async def forget_session(self, chat_id: int) -> None:
        """Drop a chat's session entirely: disconnect + remove from the pool AND
        forget the persisted re-attach mapping, so the NEXT message starts a FRESH
        session. Used to self-heal from a stalled/stuck session (e.g. a broken
        re-attach that never produced a response)."""
        await self.remove_client(chat_id)
        if self._session_store:
            self._session_store.remove(chat_id)
        self._last_reattach.pop(chat_id, None)
        self.person_requests.forget(chat_id)
        logger.info("Forgot session for chat_id %d (stall recovery)", chat_id)

    async def _evict_oldest(self) -> None:
        if not self._sessions:
            return
        oldest = min(
            self._sessions, key=lambda c: self._sessions[c].last_activity,
        )
        await self.remove_client(oldest)

    async def cleanup_idle(self, max_idle_minutes: int = 60) -> list[int]:
        """Disconnect sessions idle past the threshold; return the dropped chat_ids
        (so the caller can notify them). Removal is the dedup: a chat won't appear
        again until its next message recreates the session."""
        now = datetime.now()
        to_remove = []
        async with self._lock:
            for chat_id, session in self._sessions.items():
                if (now - session.last_activity).total_seconds() > max_idle_minutes * 60:
                    to_remove.append(chat_id)
        for chat_id in to_remove:
            await self.remove_client(chat_id)
        return to_remove

    async def shutdown(self) -> None:
        async with self._lock:
            chat_ids = list(self._sessions.keys())
        for chat_id in chat_ids:
            await self.remove_client(chat_id)

    @property
    def active_count(self) -> int:
        return len(self._sessions)

    def get_session_info(self, chat_id: int) -> SessionMetadata | None:
        return self._sessions.get(chat_id)
