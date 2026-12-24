# tests/ai/test_llm_client.py
import asyncio

import pytest

pytest.importorskip("copilot")

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from beehive.ai.llm_client import (
    _deny_all_permissions,
    _reject_user_input,
    _require_tool_free_capability,
    list_models,
    run_data_only_prompt,
    tool_free_client,
)
from beehive.ai.model_catalog import ListedModel


def test_module_exposes_no_tool_permissive_entry_point():
    """The tool-free guarantee is structural, not a convention: there is no second, tool-
    permissive entry point a future caller could reach for. A ranking prompt embeds
    publisher-controlled item titles and bodies (prompt_builder._render_candidates) and a
    comment-summary prompt embeds a raw third-party comment, so no caller in this app has a
    "trusted prompt" that would justify one."""
    import beehive.ai.llm_client as llm_client

    assert not hasattr(llm_client, "run_prompt")
    source = Path(llm_client.__file__).read_text()
    assert "PermissionHandler" not in source




# ============================================================================
# run_data_only_prompt: the tool-free entry point for prompts holding untrusted text
# ============================================================================

class _FakeCopilotClient:
    """Stands in for `copilot.CopilotClient` in tests, with a real `create_session` method
    (not a bare MagicMock) so `_require_tool_free_capability`'s `inspect.signature` check
    exercises the actual parameter list -- including `available_tools` -- instead of being
    bypassed by a Mock's auto-generated attributes. `next_session` is set by each test before
    the client is constructed; `create_session` returns it once instantiated."""
    next_session: object = None
    last_instance: "_FakeCopilotClient | None" = None

    def __init__(self):
        self.start = AsyncMock()
        self.stop = AsyncMock()
        self.force_stop = AsyncMock()
        self.delete_session = AsyncMock()
        self.create_session = AsyncMock(return_value=_FakeCopilotClient.next_session)
        _FakeCopilotClient.last_instance = self

    async def create_session(self, *, model=None, available_tools=None,
                              on_permission_request=None, on_user_input_request=None):
        raise NotImplementedError  # shadowed per-instance in __init__


@pytest.mark.asyncio
async def test_run_data_only_prompt_returns_response_content():
    from copilot.session_events import AssistantMessageData

    fake_response = MagicMock()
    fake_response.data = AssistantMessageData(content="ok", message_id="m1")
    fake_session = AsyncMock()
    fake_session.send_and_wait.return_value = fake_response
    _FakeCopilotClient.next_session = fake_session

    with patch("copilot.CopilotClient", _FakeCopilotClient) as client_cls:
        result = await run_data_only_prompt("summarize this", model="claude-haiku-4.5",
                                             timeout=30.0)

    assert result == "ok"
    client_cls.last_instance.start.assert_awaited_once()
    client_cls.last_instance.stop.assert_awaited_once()
    fake_session.send_and_wait.assert_awaited_once_with("summarize this", timeout=30.0)


@pytest.mark.asyncio
async def test_run_data_only_prompt_creates_session_with_empty_tool_allowlist():
    """available_tools=[] is what the SDK docs say takes precedence over every other tool
    source (built-in, MCP, custom) and, empty, leaves nothing available -- this is the actual
    tool-free guarantee, not just a permission-handler convention."""
    from copilot.session_events import AssistantMessageData

    fake_response = MagicMock()
    fake_response.data = AssistantMessageData(content="ok", message_id="m1")
    fake_session = AsyncMock()
    fake_session.send_and_wait.return_value = fake_response
    _FakeCopilotClient.next_session = fake_session

    with patch("copilot.CopilotClient", _FakeCopilotClient) as client_cls:
        await run_data_only_prompt("x", model="claude-haiku-4.5")

    _, kwargs = client_cls.last_instance.create_session.call_args
    assert kwargs["available_tools"] == []
    assert kwargs["on_permission_request"] is not None
    assert kwargs["on_user_input_request"] is not None


@pytest.mark.asyncio
async def test_run_data_only_prompt_raises_on_none_response():
    fake_session = AsyncMock()
    fake_session.send_and_wait.return_value = None
    _FakeCopilotClient.next_session = fake_session

    with patch("copilot.CopilotClient", _FakeCopilotClient):
        with pytest.raises(RuntimeError, match="no response"):
            await run_data_only_prompt("x", model="claude-haiku-4.5")


def test_deny_all_permissions_rejects_rather_than_approves():
    from copilot.rpc import PermissionDecisionReject

    result = _deny_all_permissions(object(), {"session_id": "s1"})

    assert isinstance(result, PermissionDecisionReject)
    assert result.kind == "reject"


def test_reject_user_input_raises_instead_of_answering():
    """Belt-and-braces: with available_tools=[], the ask_user tool (a builtin tool per the
    SDK's BUILTIN_TOOLS_ISOLATED list) should never be reachable at all, so this handler
    should never fire in practice -- but if it ever does, it must fail loudly rather than
    quietly answering on the user's behalf like run_prompt's `_decline_user_input` does."""
    with pytest.raises(RuntimeError, match="tool-free"):
        _reject_user_input({"question": "proceed?"}, {"session_id": "s1"})


def test_require_tool_free_capability_accepts_the_installed_sdk():
    """Regression guard: confirms the verified mechanism (available_tools=...) still exists
    on the installed github-copilot-sdk's CopilotClient.create_session."""
    from copilot import CopilotClient

    _require_tool_free_capability(CopilotClient)  # must not raise


def test_require_tool_free_capability_fails_fast_when_sdk_lacks_available_tools():
    class _SDKWithoutToolFilter:
        def create_session(self, *, model=None, on_permission_request=None):
            raise AssertionError("should never be called")

    with pytest.raises(RuntimeError, match="available_tools"):
        _require_tool_free_capability(_SDKWithoutToolFilter)


@pytest.mark.asyncio
async def test_run_data_only_prompt_never_falls_back_to_approve_all_when_sdk_is_incapable():
    """If the installed SDK can't express a tool-free session, run_data_only_prompt must fail
    explicitly instead of silently starting a tool-permissive session (e.g. approve_all)."""
    class _SDKWithoutToolFilter:
        def __init__(self):
            raise AssertionError(
                "CopilotClient must never be instantiated once the tool-free capability "
                "check has failed")

        def create_session(self, *, model=None, on_permission_request=None):
            raise AssertionError("should never be called")

    with patch("copilot.CopilotClient", _SDKWithoutToolFilter):
        with pytest.raises(RuntimeError, match="available_tools"):
            await run_data_only_prompt("x", model="claude-haiku-4.5")


# ============================================================================
# list_models: reads the account's model list, never opens a session
# ============================================================================

class _ListingClient:
    listed: list = []
    error: BaseException | None = None
    last_instance: "_ListingClient | None" = None

    def __init__(self):
        self.start = AsyncMock()
        self.stop = AsyncMock()
        self.create_session = AsyncMock()
        if _ListingClient.error is not None:
            self.list_models = AsyncMock(side_effect=_ListingClient.error)
        else:
            self.list_models = AsyncMock(return_value=_ListingClient.listed)
        _ListingClient.last_instance = self


@pytest.mark.asyncio
async def test_list_models_returns_plain_models_and_never_opens_a_session():
    from types import SimpleNamespace

    _ListingClient.error = None
    _ListingClient.listed = [
        SimpleNamespace(id="auto", name="Auto", policy=None),
        SimpleNamespace(id="gpt-6-sol", name="GPT-6 Sol", policy=SimpleNamespace(state="enabled")),
    ]
    with patch("copilot.CopilotClient", _ListingClient):
        models = await list_models()

    assert models == [
        ListedModel("auto", "Auto", None), ListedModel("gpt-6-sol", "GPT-6 Sol", "enabled")]
    client = _ListingClient.last_instance
    client.start.assert_awaited_once()
    client.stop.assert_awaited_once()
    client.create_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_models_stops_its_client_when_listing_fails():
    _ListingClient.error = RuntimeError("not authenticated")
    try:
        with patch("copilot.CopilotClient", _ListingClient), pytest.raises(RuntimeError):
            await list_models()
    finally:
        _ListingClient.error = None

    _ListingClient.last_instance.stop.assert_awaited_once()


# ============================================================================
# Limits and clean-up
# ============================================================================

def _session(answer="ok", *, error=None):
    from copilot.session_events import AssistantMessageData

    session = AsyncMock()
    if error is not None:
        session.send_and_wait.side_effect = error
    else:
        session.send_and_wait.return_value = MagicMock(
            data=AssistantMessageData(content=answer, message_id="m1"))
    return session


async def _never(*args, **kwargs):
    await asyncio.Event().wait()


def _client(session=None, **overrides):
    _FakeCopilotClient.next_session = session or _session()
    client = _FakeCopilotClient()
    for name, side_effect in overrides.items():
        setattr(client, name, AsyncMock(side_effect=side_effect))
    return client


@pytest.fixture
def short_limits(monkeypatch):
    for name in ("_START_TIMEOUT_SECONDS", "_SESSION_CLEANUP_TIMEOUT_SECONDS",
                 "_STOP_TIMEOUT_SECONDS"):
        monkeypatch.setattr(f"beehive.ai.llm_client.{name}", 0.05)


@pytest.mark.asyncio
async def test_a_client_that_never_starts_times_out_and_is_killed(short_limits):
    client = _client(start=_never)
    with patch("copilot.CopilotClient", return_value=client) as client_cls:
        client_cls.create_session = _FakeCopilotClient.create_session
        with pytest.raises(TimeoutError, match="Starting"):
            await asyncio.wait_for(run_data_only_prompt("x"), 5)
    client.force_stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_timeout_covers_opening_the_session():
    client = _client(create_session=_never)
    with pytest.raises(TimeoutError, match="0.05s"):
        await asyncio.wait_for(run_data_only_prompt("x", timeout=0.05, client=client), 5)
    # The runtime may have created it already, so its files are removed as well.
    session_id = client.create_session.call_args.kwargs["session_id"]
    client.delete_session.assert_awaited_once_with(session_id)


@pytest.mark.asyncio
async def test_a_call_that_times_out_is_aborted_and_its_session_is_deleted():
    session = _session(error=_never)
    client = _client(session)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(run_data_only_prompt("x", timeout=0.05, client=client), 5)
    session.abort.assert_awaited_once()
    session.disconnect.assert_awaited_once()
    client.delete_session.assert_awaited_once()
    client.stop.assert_not_awaited()  # the caller owns a shared client


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, RuntimeError("Session error: 429")])
async def test_the_session_is_deleted_on_success_and_on_error(error):
    session = _session(error=error)
    client = _client(session)
    if error is None:
        assert await run_data_only_prompt("x", client=client) == "ok"
        session.abort.assert_not_awaited()
    else:
        with pytest.raises(RuntimeError, match="429"):
            await run_data_only_prompt("x", client=client)
    session.disconnect.assert_awaited_once()
    client.delete_session.assert_awaited_once_with(
        client.create_session.call_args.kwargs["session_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    ExceptionGroup("errors during CopilotClient.stop()", [ValueError("stop")]), _never,
])
@pytest.mark.parametrize("error", [None, RuntimeError("Session error: 429")])
async def test_clean_up_never_replaces_the_reply_or_the_original_error(
    short_limits, failure, error
):
    session = _session(error=error)
    session.abort.side_effect = session.disconnect.side_effect = failure
    client = _client(session, stop=failure, delete_session=failure, force_stop=failure)
    with patch("copilot.CopilotClient", return_value=client) as client_cls:
        client_cls.create_session = _FakeCopilotClient.create_session
        if error is None:
            assert await asyncio.wait_for(run_data_only_prompt("x"), 5) == "ok"
        else:
            with pytest.raises(RuntimeError, match="429"):
                await asyncio.wait_for(run_data_only_prompt("x"), 5)
    client.force_stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelling_the_caller_still_stops_the_client():
    client = _client()
    with patch("copilot.CopilotClient", return_value=client) as client_cls:
        client_cls.create_session = _FakeCopilotClient.create_session

        async def hold():
            async with tool_free_client():
                await _never()

        task = asyncio.create_task(hold())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    client.stop.assert_awaited_once()
