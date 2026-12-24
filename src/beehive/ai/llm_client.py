# src/beehive/ai/llm_client.py
"""The ONLY file in this repo that imports `copilot` (github-copilot-sdk). A thin async wrapper
around the SDK: the import is lazy (inside each entry point) and CopilotClient() auto-authenticates
via COPILOT_GITHUB_TOKEN. The 120s default timeout suits a tool-free, single-shot call, not a
multi-round web-search research prompt.

There is exactly ONE prompt entry point, and it is tool-free. (`list_models` only reads which models
the account offers; it never opens a session, so it sends no prompt.) Every prompt this app sends
embeds text it does not control -- a connector-fetched article title or body, a third-party comment, a fetched
article's extracted text, an Owner's own free-text question -- so there is no "trusted prompt"
tier to justify a second, tool-permissive one. A tool-permissive `run_prompt` used to exist for
ranking on the theory that a ranking prompt was "Beehive's own trusted text"; it was not (see
`ai/prompt_builder._render_candidates`, which interpolates publisher-controlled title/body
verbatim), so it has been removed rather than left as a footgun for the next caller.

`run_data_only_prompt` must be verifiably tool-free: no bash, no filesystem, no MCP, no ask_user
-- a prompt-injection payload hidden in fetched content must not be able to reach a single tool.
It proves this by passing `available_tools=[]`, which the SDK docs
(`CopilotClient.create_session`) state takes precedence over every other tool source (built-in,
MCP, custom) and, empty, leaves nothing available. Belt-and-braces on top of that allowlist:
`on_permission_request` denies (never approves) and `on_user_input_request` raises rather than
answering, so that if some future SDK version ever routes a capability outside the
`available_tools` gate, this fails loudly instead of quietly behaving like `approve_all`. Before
any of that, `_require_tool_free_capability` inspects the installed SDK's `create_session`
signature for the `available_tools` parameter; if a future or older SDK release doesn't expose
it, this raises immediately -- callers must never fall back to an ungated, tool-permissive
session.

`tool_free_client()` lets a caller that makes several sequential `run_data_only_prompt` calls in
one logical unit of work (e.g. one Research run's plan/sufficiency rounds and synthesis, or one
chat turn's reply+memory update) pay the SDK's subprocess-spawn/handshake cost (`client.start()`)
only once instead of once per call, by opening one `CopilotClient` and passing it to each
`run_data_only_prompt(..., client=...)` call. Passing `client` only ever changes which process
sends the prompt -- `run_data_only_prompt` still calls `create_session()` fresh for every single
call, so each prompt remains fully isolated from any other (no conversation memory or context
bleed across calls), exactly like today. Callers that omit `client` are unaffected: the default
`client=None` path is the original one-client-per-call behavior, unchanged.

Every step is bounded, because a CLI process that hangs would otherwise hold a worker until its
hard limit: start-up has its own allowance, a call's `timeout` covers opening the session as well
as the reply, and clean-up is best effort. Clean-up aborts a call that did not finish (the SDK
does not on a timeout) and deletes the session, whose prompt and reply the runtime otherwise keeps
on disk for good. It is logged when it fails and never replaces the reply or the original error."""
from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager

from beehive.ai.model_catalog import ListedModel
from beehive.ai.model_selection import DEFAULT_MODEL

_LOGGER = logging.getLogger(__name__)

# A cold start of the CLI process is slow at times, so it does not eat into a call's own timeout.
_START_TIMEOUT_SECONDS = 30.0
_LIST_MODELS_TIMEOUT_SECONDS = 60.0
_SESSION_CLEANUP_TIMEOUT_SECONDS = 10.0
# Longer than the 10 seconds the SDK itself waits for the runtime to shut down.
_STOP_TIMEOUT_SECONDS = 20.0


def _reject_user_input(request: dict, invocation: dict[str, str]) -> dict:
    raise RuntimeError(
        "Data-only Copilot session requested user input; no tool should be reachable in a "
        "tool-free session (available_tools=[]), so this indicates the tool-free guarantee "
        "did not hold. Refusing to answer rather than silently proceeding.")


def _deny_all_permissions(request: object, invocation: dict[str, str]):
    from copilot.rpc import PermissionDecisionReject

    return PermissionDecisionReject(
        feedback="Data-only Copilot session: tool execution is never permitted.")


def _require_tool_free_capability(client_cls: type) -> None:
    """Fail fast if the installed SDK can't express an empty tool allowlist.

    `available_tools` is what actually guarantees tool-free execution (see module docstring).
    If a future/older `github-copilot-sdk` release removes or renames this parameter, silently
    proceeding would mean `run_data_only_prompt` grants the full tool set to a session fed
    untrusted, attacker-influenceable text -- an explicit failure here is far safer than that.
    """
    params = inspect.signature(client_cls.create_session).parameters
    if "available_tools" not in params:
        raise RuntimeError(
            "Installed github-copilot-sdk's CopilotClient.create_session has no "
            "'available_tools' parameter, so tool-free execution cannot be guaranteed for "
            "this data-only prompt. Refusing to fall back to a tool-permissive session.")


async def _send_and_extract(session, prompt: str, timeout: float) -> str:
    from copilot.session_events import AssistantMessageData

    response = await session.send_and_wait(prompt, timeout=timeout)
    if response is None:
        raise RuntimeError("Copilot SDK returned no response before going idle")
    if not isinstance(response.data, AssistantMessageData):
        raise RuntimeError(
            f"Copilot SDK returned unexpected event data: {type(response.data).__name__}")
    return response.data.content


@asynccontextmanager
async def _limit(seconds: float, what: str) -> AsyncIterator[None]:
    """asyncio.timeout with a message, since the error text ends up in alerts and failure notes."""
    try:
        async with asyncio.timeout(seconds):
            yield
    except TimeoutError as exc:
        raise TimeoutError(f"{what} timed out after {seconds:g}s") from exc


async def _clean_up(what: str, step: Awaitable[object], timeout: float) -> bool:
    """Awaits one clean-up step within `timeout`, logging a failure instead of raising it."""
    try:
        async with _limit(timeout, what):
            await step
    except Exception as exc:  # stop() raises an ExceptionGroup, which this covers
        _LOGGER.warning("Copilot clean-up: %s failed: %s", what, exc)
        return False
    return True


@asynccontextmanager
async def _started_client(client) -> AsyncIterator[object]:
    started = stopped = False
    try:
        async with _limit(_START_TIMEOUT_SECONDS, "Starting the Copilot client"):
            await client.start()
        started = True
        yield client
    finally:
        try:
            if started:
                stopped = await _clean_up("client stop", client.stop(), _STOP_TIMEOUT_SECONDS)
        finally:
            # A client that never started, would not stop, or whose stop was cancelled must not
            # leave its CLI process behind.
            if not stopped:
                await _clean_up(
                    "client force stop", client.force_stop(), _SESSION_CLEANUP_TIMEOUT_SECONDS)


async def _discard_session(client, session, session_id: str, *, finished: bool) -> None:
    """Ends the session and removes its files. One step failing does not skip the next."""
    if session is not None:
        if not finished:
            await _clean_up("abort", session.abort(), _SESSION_CLEANUP_TIMEOUT_SECONDS)
        await _clean_up("disconnect", session.disconnect(), _SESSION_CLEANUP_TIMEOUT_SECONDS)
    await _clean_up(
        "session deletion", client.delete_session(session_id), _SESSION_CLEANUP_TIMEOUT_SECONDS)


async def _prompt_in_new_session(client, prompt: str, model: str, timeout: float) -> str:
    # Our own id, so that a session whose creation timed out can be deleted as well.
    session_id = str(uuid.uuid4())
    session = None
    finished = False
    try:
        async with _limit(timeout, "AI model call"):
            session = await client.create_session(
                session_id=session_id,
                model=model,
                available_tools=[],
                on_permission_request=_deny_all_permissions,
                on_user_input_request=_reject_user_input,
            )
            answer = await _send_and_extract(session, prompt, timeout)
        finished = True
        return answer
    finally:
        await _clean_up(
            "session clean-up",
            _discard_session(client, session, session_id, finished=finished),
            _SESSION_CLEANUP_TIMEOUT_SECONDS)


@asynccontextmanager
async def tool_free_client() -> AsyncIterator[object]:
    """Starts one `CopilotClient` for reuse across several `run_data_only_prompt(..., client=...)`
    calls, stopping it on exit regardless of how the `with` block ends. See the module docstring
    for why this exists and what it does (and does not) change about per-call isolation."""
    from copilot import CopilotClient

    _require_tool_free_capability(CopilotClient)

    async with _started_client(CopilotClient()) as client:
        yield client


async def run_data_only_prompt(
        prompt: str, model: str = DEFAULT_MODEL, timeout: float = 120.0, *,
        client: object | None = None) -> str:
    """Tool-free call for prompts that embed untrusted text (e.g. a fetched article body).

    See the module docstring for why this needs its own entry point and how the tool-free
    guarantee is verified rather than assumed.

    If `client` is given (e.g. from `tool_free_client()`), it is reused as-is instead of starting
    and stopping a new one -- but `create_session()` is still called fresh here every time, so
    this call remains exactly as isolated from any other prompt sent on the same `client` as it
    is today. If `client` is omitted (the default), behavior is unchanged from before: a new
    `CopilotClient` is started for this call alone and stopped before returning.

    `timeout` covers the session and the reply; starting a client has its own allowance.
    """
    if client is not None:
        return await _prompt_in_new_session(client, prompt, model, timeout)

    async with tool_free_client() as owned_client:
        return await _prompt_in_new_session(owned_client, prompt, model, timeout)


async def list_models() -> list[ListedModel]:
    """The models this Copilot account offers, as `CopilotClient.list_models()` reports them.

    It never creates a session, so no prompt is sent and no tool is reachable. It starts and
    stops its own client, because the model list refreshes only about once a day
    (ai/model_catalog.py)."""
    from copilot import CopilotClient

    async with _started_client(CopilotClient()) as client:
        async with _limit(_LIST_MODELS_TIMEOUT_SECONDS, "Listing the Copilot models"):
            models = await client.list_models()
    return [
        ListedModel(model.id, model.name, model.policy.state if model.policy else None)
        for model in models
    ]
