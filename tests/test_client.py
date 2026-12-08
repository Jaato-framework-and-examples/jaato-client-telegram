"""
Tests for jaato-client-telegram.

This test suite validates the core components:
- Configuration loading
- Session pool management
- Response rendering and message splitting
- Event streaming with flush mode handling
- (Integration tests require running jaato server)
"""

import pytest
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

from jaato_client_telegram.renderer import split_preserving_paragraphs, StreamingContext
from jaato_client_telegram.request_attribution import PersonRequests


@dataclass
class MockEvent:
    """Mock SDK event for testing."""
    type: str
    source: str | None = None
    mode: str | None = None
    text: str = ""
    request_id: str | None = None
    tool_name: str | None = None
    formatted_text: str | None = None
    # Mirrors the real TurnCompletedEvent field (jaato-server #544); default "stop"
    # matches the SDK schema so a plain TURN_COMPLETED reads as a normal finish.
    finish_reason: str = "stop"


class TestResponseRenderer:
    """Test message splitting and rendering logic."""

    def test_split_short_text(self):
        """Short text should not be split."""
        text = "Hello, world!"
        chunks = split_preserving_paragraphs(text, max_len=4096)
        assert len(chunks) == 1
        assert chunks[0] == text

    def test_split_long_paragraph(self):
        """Single long paragraph should be split at character boundaries."""
        text = "A" * 5000
        chunks = split_preserving_paragraphs(text, max_len=4096)
        assert len(chunks) == 2
        assert len(chunks[0]) == 4096
        assert len(chunks[1]) == 904

    def test_split_preserves_paragraphs(self):
        """Paragraph boundaries should be preserved."""
        text = "First paragraph.\n\nSecond paragraph.\n\nThird paragraph."
        chunks = split_preserving_paragraphs(text, max_len=50)

        # Should split into multiple chunks
        assert len(chunks) > 1

        # First chunk should have first paragraph
        assert "First paragraph" in chunks[0]

        # No paragraph should be broken mid-sentence (if it fits)
        # This is a soft requirement - very long paragraphs will be broken

    def test_split_empty_text(self):
        """Empty text should return empty list."""
        chunks = split_preserving_paragraphs("", max_len=4096)
        assert len(chunks) == 0

    def test_split_multiple_short_paragraphs(self):
        """Multiple short paragraphs should be combined into one chunk."""
        text = "Para 1\n\nPara 2\n\nPara 3"
        chunks = split_preserving_paragraphs(text, max_len=100)
        assert len(chunks) == 1
        assert "Para 1" in chunks[0]
        assert "Para 2" in chunks[0]
        assert "Para 3" in chunks[0]

    def test_split_respects_max_len(self):
        """All chunks should respect max length."""
        text = "A" * 10000
        max_len = 1000
        chunks = split_preserving_paragraphs(text, max_len=max_len)

        for chunk in chunks:
            assert len(chunk) <= max_len


class TestEventStreaming:
    """Test event streaming with proper flush mode handling."""


    @pytest.mark.asyncio
    async def test_text_only_response_no_flush(self):
        """Text-only responses (no flush signal) still get emitted at turn end."""
        from jaato_client_telegram.renderer import ResponseRenderer
        from unittest.mock import AsyncMock, MagicMock

        renderer = ResponseRenderer()

        mock_message = MagicMock()
        mock_message.answer = AsyncMock(return_value=MagicMock())
        mock_message.bot.send_chat_action = AsyncMock()
        mock_message.chat.id = 123

        # Text-only response (no tool calls, no flush)
        events = [
            MockEvent(type="agent.output", source="model", mode="write", text="Hello!"),
            MockEvent(type="agent.output", source="model", mode="append", text=" How can I help?"),
            MockEvent(type="turn.completed"),
        ]

        async def event_generator():
            for e in events:
                yield e

        ctx = await renderer.stream_response(
            mock_message, event_generator(), person_requests=PersonRequests()
        )

        # The narration was emitted (buffer drained, not left accumulated).
        sent = " ".join(str(c.args[0]) for c in mock_message.answer.call_args_list if c.args)
        assert "Hello!" in sent
        assert "How can I help?" in sent
        assert not ctx.accumulated_text

    @pytest.mark.asyncio
    async def test_system_message_rendered_once(self):
        """A SYSTEM_MESSAGE notice renders as ONE converted message — not the
        raw '**System**' + HTML '<b>System</b>' duplicate it used to (regression:
        the '[apparmor] profile provisioned' notice appeared twice on revive)."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from jaato_client_telegram.renderer import ResponseRenderer

        renderer = ResponseRenderer()
        mock_message = MagicMock()
        mock_message.answer = AsyncMock(return_value=MagicMock())
        mock_message.bot.send_chat_action = AsyncMock()
        mock_message.chat.id = 123

        events = [
            SimpleNamespace(
                type="system.message",
                message="[apparmor] profile provisioned; runner spawned",
                style="info",
            ),
            MockEvent(type="agent.output", source="model", mode="write", text="Done."),
            MockEvent(type="turn.completed"),
            MockEvent(type="agent.completed"),
        ]

        async def event_generator():
            for e in events:
                yield e

        await renderer.stream_response(
            mock_message, event_generator(), person_requests=PersonRequests()
        )

        sends = [str(c.args[0]) for c in mock_message.answer.call_args_list if c.args]
        provisioned = [s for s in sends if "profile provisioned" in s]
        assert len(provisioned) == 1, f"system notice sent {len(provisioned)}x: {provisioned}"
        assert "<b>System</b>" in provisioned[0]     # converted (bold)
        assert "**System**" not in provisioned[0]    # not raw literal asterisks

    @pytest.mark.asyncio
    async def test_abnormal_finish_reason_surfaces_notice(self):
        """A TURN_COMPLETED with an abnormal finish_reason (max_tokens/safety/
        error) surfaces the exact server-parity notice — even though the model
        DID produce output (the gap the old empty-output guard missed)."""
        from unittest.mock import AsyncMock, MagicMock

        from jaato_client_telegram.renderer import ResponseRenderer

        renderer = ResponseRenderer()
        mock_message = MagicMock()
        mock_message.answer = AsyncMock(return_value=MagicMock())
        mock_message.bot.send_chat_action = AsyncMock()
        mock_message.chat.id = 123

        events = [
            MockEvent(type="agent.output", source="model", mode="write",
                      text="A partial answer that got cut"),
            MockEvent(type="turn.completed", finish_reason="max_tokens"),
            MockEvent(type="agent.completed"),
        ]

        async def event_generator():
            for e in events:
                yield e

        await renderer.stream_response(
            mock_message, event_generator(), person_requests=PersonRequests()
        )

        sends = [str(c.args[0]) for c in mock_message.answer.call_args_list if c.args]
        notice = [s for s in sends if "Model stopped early" in s]
        assert len(notice) == 1, f"abnormal notice sent {len(notice)}x: {notice}"
        assert notice[0] == (
            "Model stopped early: hit the output-token limit (max_tokens); "
            "the response is truncated."
        )

    @pytest.mark.asyncio
    async def test_normal_finish_reason_stays_silent(self):
        """The normal finishes must NOT surface any abnormal-finish notice:
        "stop" (turn done), "tool_use" (model is calling a tool), "unknown"
        (provider reported no clear reason — the server treats it as normal too;
        audio-output `voz` turns land here), and a missing/None reason."""
        from unittest.mock import AsyncMock, MagicMock

        from jaato_client_telegram.renderer import ResponseRenderer

        renderer = ResponseRenderer()
        mock_message = MagicMock()
        mock_message.answer = AsyncMock(return_value=MagicMock())
        mock_message.bot.send_chat_action = AsyncMock()
        mock_message.chat.id = 123

        events = [
            MockEvent(type="agent.output", source="model", mode="write", text="mid"),
            MockEvent(type="turn.completed", finish_reason="tool_use"),
            MockEvent(type="agent.output", source="model", mode="append", text=" more"),
            MockEvent(type="turn.completed", finish_reason="unknown"),   # e.g. a voz audio turn
            MockEvent(type="turn.completed", finish_reason=None),         # provider gave none
            MockEvent(type="agent.output", source="model", mode="append", text=" and final"),
            MockEvent(type="turn.completed", finish_reason="stop"),
            MockEvent(type="agent.completed"),
        ]

        async def event_generator():
            for e in events:
                yield e

        await renderer.stream_response(
            mock_message, event_generator(), person_requests=PersonRequests()
        )

        sends = [str(c.args[0]) for c in mock_message.answer.call_args_list if c.args]
        assert not [s for s in sends if "Model stopped early" in s]

    @pytest.mark.asyncio
    async def test_help_text_event_renders_help_body(self):
        """A HELP_TEXT event (e.g. from `%<prompt> --help`) renders its (text,
        style) pager lines as one monospace message. The daemon answers a pure
        help-ref with a HelpTextEvent + synthetic TURN_COMPLETED (no model turn,
        server PR #551); this case is what makes the help visible instead of an
        empty/stalled turn."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from jaato_client_telegram.renderer import ResponseRenderer

        renderer = ResponseRenderer()
        mock_message = MagicMock()
        mock_message.answer = AsyncMock(return_value=MagicMock())
        mock_message.bot.send_chat_action = AsyncMock()
        mock_message.chat.id = 123

        events = [
            SimpleNamespace(
                type="help.text",
                lines=[
                    ("USAGE: %travel-plan-request <destination>", "bold"),
                    ("  destination   where you want to go", ""),
                ],
            ),
            MockEvent(type="turn.completed", finish_reason="stop"),
            MockEvent(type="agent.completed"),
        ]

        async def event_generator():
            for e in events:
                yield e

        await renderer.stream_response(
            mock_message, event_generator(), person_requests=PersonRequests()
        )

        sends = [str(c.args[0]) for c in mock_message.answer.call_args_list if c.args]
        help_msgs = [s for s in sends if "travel-plan-request" in s]
        assert len(help_msgs) == 1, f"help sent {len(help_msgs)}x: {help_msgs}"
        assert "<pre>" in help_msgs[0]                       # monospace block
        assert "USAGE: %travel-plan-request" in help_msgs[0]  # header line text
        assert "where you want to go" in help_msgs[0]         # param line text

    @pytest.mark.asyncio
    async def test_mid_turn_injection_starts_a_new_bubble(self):
        """A mid-turn user steer: the model's reply must be its OWN bubble, not
        glued onto the tail of the narrative it interrupted. The
        MID_TURN_PROMPT_INJECTED event flushes the narration as a separate
        message so the reply starts fresh."""
        from unittest.mock import AsyncMock, MagicMock

        from jaato_client_telegram.renderer import ResponseRenderer

        renderer = ResponseRenderer()
        mock_message = MagicMock()
        mock_message.answer = AsyncMock(return_value=MagicMock())
        mock_message.bot.send_chat_action = AsyncMock()
        mock_message.chat.id = 123

        events = [
            MockEvent(type="agent.output", source="model", mode="write",
                      text="Working on the analysis now"),
            MockEvent(type="mid_turn_prompt.injected", text="stop"),
            MockEvent(type="agent.output", source="model", mode="write",
                      text="Stopped as requested."),
            MockEvent(type="agent.completed"),
        ]

        async def event_generator():
            for e in events:
                yield e

        await renderer.stream_response(
            mock_message, event_generator(), person_requests=PersonRequests()
        )

        sends = [str(c.args[0]) for c in mock_message.answer.call_args_list if c.args]
        assert any("Working on the analysis" in s for s in sends), "narration bubble missing"
        assert any("Stopped as requested" in s for s in sends), "reply bubble missing"
        # Narration and steer reply are DISTINCT bubbles, never one glued message.
        assert not any(
            "Working on the analysis" in s and "Stopped as requested" in s for s in sends
        ), "narration and steer reply were glued into one bubble"


class TestConfig:
    """Test configuration loading."""

    def test_env_var_substitution(self):
        """Environment variables should be substituted in config."""
        import os
        import tempfile

        # Set env var
        os.environ["TEST_VAR"] = "test_value"

        # Create temp config file
        config_content = """
telegram:
  bot_token: "${TEST_VAR}"
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write(config_content)
            temp_path = f.name

        try:
            from jaato_client_telegram.config import load_config

            config = load_config(temp_path)
            assert config.telegram.bot_token == "test_value"

        finally:
            os.unlink(temp_path)
            del os.environ["TEST_VAR"]


class TestWorkspacePathResolution:
    """send_to_telegram / show_image resolve a tool-supplied path against the
    workspace: the confined runner (notebook/cli) emits workspace-relative paths
    (e.g. `plan.pdf`), but this unconfined bot has a different CWD — so a raw
    Path() would look in the wrong place and report a real file as 'not found'."""

    def test_relative_path_resolves_against_workspace(self):
        from pathlib import Path

        from jaato_client_telegram.host_tools import _resolve_workspace_path

        assert _resolve_workspace_path("plan.pdf", "/ws") == Path("/ws/plan.pdf")
        assert _resolve_workspace_path("a/b/plan.pdf", "/ws") == Path("/ws/a/b/plan.pdf")

    def test_absolute_path_used_as_is(self):
        from pathlib import Path

        from jaato_client_telegram.host_tools import _resolve_workspace_path

        assert _resolve_workspace_path("/abs/plan.pdf", "/ws") == Path("/abs/plan.pdf")

    def test_no_workspace_uses_path_as_is(self):
        from pathlib import Path

        from jaato_client_telegram.host_tools import _resolve_workspace_path

        assert _resolve_workspace_path("plan.pdf", None) == Path("plan.pdf")
        assert _resolve_workspace_path("plan.pdf", "") == Path("plan.pdf")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
