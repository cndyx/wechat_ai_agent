from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from agent_bridge.models import (
    AgentRequest,
    HealthStatus,
    NativeSession,
    ProviderRun,
    TextDeltaCallback,
    new_id,
)
from agent_bridge.sessions.context import render_request_prompt

logger = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class CodexAdapterSettings:
    model: str | None = None
    fallback_models: tuple[str, ...] = ()
    sandbox: str = "workspace-write"
    approval_mode: str = "deny_all"
    base_instructions: str | None = None
    project_id: str | None = None


class CodexAdapter:
    provider = "codex"
    supports_user_input = True

    def __init__(self, settings: CodexAdapterSettings | None = None) -> None:
        self.settings = settings or CodexAdapterSettings()
        self._client: Any = None
        self._threads: dict[str, Any] = {}
        self._thread_models: dict[str, str | None] = {}
        self._turns: dict[str, Any] = {}
        self._input_handlers = {}
        self._input_requests = set()

    async def _get_client(self) -> Any:
        if self._client is None:
            try:
                from openai_codex import AsyncCodex
            except ImportError as exc:
                raise RuntimeError(
                    "Codex adapter requires: pip install -e .[codex]"
                ) from exc
            from openai_codex.client import CodexConfig
            from .codex_input import install_input_handler
            self._client = AsyncCodex(CodexConfig(config_overrides=(
                'features.default_mode_request_user_input=false',
                'memories.use_memories=false',
                'memories.generate_memories=false',
            )))
            install_input_handler(self._client, self._request_input, self._input_requests)
        return self._client

    async def _request_input(self, params):
        handler = self._input_handlers.get(params.get('threadId'))
        return await handler(params) if handler else {'answers': {}}

    def _sdk_options(self) -> dict[str, Any]:
        from openai_codex import ApprovalMode, Sandbox

        sandbox = {
            "read-only": Sandbox.read_only,
            "workspace-write": Sandbox.workspace_write,
            "full-access": Sandbox.full_access,
        }.get(self.settings.sandbox)
        approval = {
            # SDK names approval_policy=never "deny_all" (escalations only).
            # With full-access there is no sandbox boundary to escalate across.
            "never": ApprovalMode.deny_all,
            "deny_all": ApprovalMode.deny_all,
            "auto_review": ApprovalMode.auto_review,
        }.get(self.settings.approval_mode)
        if sandbox is None or approval is None:
            raise ValueError("Invalid Codex sandbox or approval mode")
        return {
            "sandbox": sandbox,
            "approval_mode": approval,
            "base_instructions": self.settings.base_instructions,
        }

    async def create_session(
        self, unified_session_id: str, working_directory: str, model: str | None = None
    ) -> NativeSession:
        client = await self._get_client()
        options = self._sdk_options()
        model = model or self.settings.model
        if self.settings.project_id:
            # SDK 0.177.4 exposes projectId on the wire, not on AsyncCodex.thread_start.
            # It must be set at creation, before the first turn persists a rollout.
            from openai_codex import AsyncThread
            from openai_codex.api import ThreadStartParams, _approval_mode_settings, _sandbox_mode

            await client._ensure_initialized()
            policy, reviewer = _approval_mode_settings(options["approval_mode"])
            params = ThreadStartParams(
                cwd=working_directory, model=model, base_instructions=options["base_instructions"],
                approval_policy=policy, approvals_reviewer=reviewer, sandbox=_sandbox_mode(options["sandbox"]),
            ).model_dump(by_alias=True, exclude_none=True, mode="json")
            params["projectId"] = self.settings.project_id
            started = await client._client.thread_start(params)
            thread = AsyncThread(client, started.thread.id)
        else:
            thread = await client.thread_start(cwd=working_directory, model=model, **options)
        self._threads[thread.id] = thread
        self._thread_models[thread.id] = model
        return NativeSession(
            id=new_id("native"),
            unified_session_id=unified_session_id,
            provider=self.provider,
            native_session_id=thread.id,
            working_directory=working_directory,
            model=model,
        )

    async def name_session(self, native_id: str, name: str) -> None:
        await self._threads[native_id].set_name(name)

    async def archive_session(self, native_id: str) -> None:
        client = await self._get_client()
        try:
            await client.thread_archive(native_id)
        except Exception as exc:
            # Codex reports an already archived thread as a missing active rollout.
            # Confirm it is actually archived; never swallow an unknown/missing ID.
            if 'no rollout found' not in str(exc).lower():
                raise
            cursor = None
            while True:
                page = await client.thread_list(archived=True, limit=100, cursor=cursor)
                if any(thread.id == native_id for thread in page.data):
                    break
                cursor = page.next_cursor
                if not cursor:
                    raise exc
        self._threads.pop(native_id, None)
        self._thread_models.pop(native_id, None)

    async def resume_session(self, native: NativeSession, *, unarchive: bool = True) -> None:
        if native.native_session_id in self._threads:
            return
        client = await self._get_client()
        options = dict(cwd=native.working_directory,
                       model=native.model or self.settings.model,
                       **self._sdk_options())
        if not unarchive:
            # Startup only needs the live thread handle, not a copy of its history.
            options["include_turns"] = False
        try:
            thread = await client.thread_resume(native.native_session_id, **options)
        except Exception as exc:
            if not self._is_archived_session_error(exc):
                raise
            if not unarchive:
                return
            unarchive_thread = getattr(client, "thread_unarchive", None)
            if unarchive_thread is None:
                raise RuntimeError(
                    f"Codex session {native.native_session_id} 已归档，当前 SDK 不支持自动解档"
                ) from exc
            logger.warning(
                "Codex session 已归档，自动解档后重试: session=%s",
                native.native_session_id,
            )
            await unarchive_thread(native.native_session_id)
            thread = await client.thread_resume(native.native_session_id, **options)
        self._threads[native.native_session_id] = thread
        self._thread_models[native.native_session_id] = (
            native.model or self.settings.model
        )

    async def run(
        self,
        native: NativeSession,
        request: AgentRequest,
        on_text_delta: TextDeltaCallback | None = None,
        on_progress: TextDeltaCallback | None = None,
        on_user_input=None,
    ) -> ProviderRun:
        await self.resume_session(native)
        thread = self._threads[native.native_session_id]
        turn_input = self._turn_input(render_request_prompt(request), request.input_attachments)
        candidates = self._model_candidates(native, thread.id)
        for index, model in enumerate(candidates):
            turn = None
            try:
                if on_user_input is not None:
                    self._input_handlers[thread.id] = on_user_input
                turn = await thread.turn(turn_input, model=model, effort="medium")
                self._turns[request.job_id] = turn
                if on_text_delta is None and on_progress is None:
                    result = await turn.run()
                else:
                    result = await self._run_stream(turn, on_text_delta, on_progress)
            except asyncio.CancelledError:
                if turn is not None:
                    with suppress(Exception):
                        await turn.interrupt()
                raise
            except RuntimeError as exc:
                if not self._is_capacity_error(exc) or index + 1 >= len(candidates):
                    raise
                logger.warning(
                    "Codex 模型容量不足，切换备用模型: current=%s fallback=%s",
                    model or "default",
                    candidates[index + 1] or "default",
                )
                continue
            finally:
                self._input_handlers.pop(thread.id, None)
                if self._turns.get(request.job_id) is turn:
                    self._turns.pop(request.job_id, None)
            self._thread_models[thread.id] = model
            return ProviderRun(tuple(result.items), result, thread.id)
        raise RuntimeError("No Codex model candidates configured")

    def _model_candidates(
        self, native: NativeSession, thread_id: str
    ) -> tuple[str | None, ...]:
        preferred = self._thread_models.get(thread_id)
        primary = native.model or self.settings.model
        ordered = (
            *((preferred,) if preferred is not None else ()),
            primary,
            *self.settings.fallback_models,
        )
        candidates: list[str | None] = []
        for model in ordered:
            normalized = model.strip() if isinstance(model, str) else None
            if normalized == "":
                normalized = None
            if normalized not in candidates:
                candidates.append(normalized)
        return tuple(candidates or (None,))

    @staticmethod
    def _is_capacity_error(error: RuntimeError) -> bool:
        return "selected model is at capacity" in str(error).lower()

    @staticmethod
    def _is_archived_session_error(error: Exception) -> bool:
        message = str(error).lower()
        return "session" in message and "archived" in message

    @staticmethod
    async def _run_stream(turn: Any, on_text_delta: TextDeltaCallback | None, on_progress: TextDeltaCallback | None = None) -> Any:
        from openai_codex._run import _collect_async_turn_result
        from openai_codex.generated.v2_all import AgentMessageDeltaNotification, ItemCompletedNotification, MessagePhase

        async def observed_stream():
            async for event in turn.stream():
                payload = event.payload
                if (
                    on_text_delta is not None
                    and isinstance(payload, AgentMessageDeltaNotification)
                    and payload.turn_id == turn.id
                    and payload.delta
                ):
                    await on_text_delta(payload.delta)
                if (on_progress is not None and isinstance(payload, ItemCompletedNotification)
                        and payload.turn_id == turn.id):
                    item = payload.item.root
                    if item.type == 'agentMessage' and item.phase == MessagePhase.commentary:
                        await on_progress(item.text)
                yield event

        return await _collect_async_turn_result(observed_stream(), turn_id=turn.id)

    @staticmethod
    def _turn_input(prompt, attachments):
        images = [item for item in attachments if item.kind == 'image' and item.path]
        if not images:
            return prompt
        from openai_codex import LocalImageInput, TextInput
        return [TextInput(prompt), *(LocalImageInput(str(item.path)) for item in images)]

    async def steer(self, job_id, prompt, attachments=()):
        """False means the exact task is no longer active; other errors propagate."""
        turn = self._turns.get(job_id)
        if turn is None:
            return False
        from openai_codex.errors import InvalidRequestError
        try:
            await turn.steer(self._turn_input(prompt, attachments))
        except InvalidRequestError as exc:
            if 'no active turn' in str(exc).lower():
                return False
            raise
        return True

    async def cancel(self, job_id: str) -> None:
        turn = self._turns.get(job_id)
        if turn is not None:
            await turn.interrupt()

    async def health_check(self) -> HealthStatus:
        try:
            client = await self._get_client()
            account = await client.account()
        except Exception as exc:  # noqa: BLE001 - health checks must report SDK failures
            return HealthStatus(False, f"{type(exc).__name__}: {exc}")
        return HealthStatus(True, f"Codex SDK ready; account={bool(account)}")

    async def close(self) -> None:
        for pending in list(self._input_requests):
            pending.cancel()
        if self._client is not None:
            await self._client.close()
        self._client = None
        self._threads.clear()
        self._thread_models.clear()
        self._turns.clear()
