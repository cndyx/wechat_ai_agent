from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge.agents.codex import CodexAdapter, CodexAdapterSettings
from agent_bridge.models import (
    AgentContext,
    AgentRequest,
    Attachment,
    ConversationType,
    NativeSession,
    UnifiedMessage,
)


def test_codex_sdk_exports_expected_security_options() -> None:
    pytest.importorskip("openai_codex")
    options = CodexAdapter()._sdk_options()

    assert options["sandbox"].value == "workspace-write"
    assert options["approval_mode"].value == "deny_all"


async def test_bridge_codex_defaults_disable_questions_and_local_memories():
    adapter = CodexAdapter()
    client = await adapter._get_client()
    try:
        overrides = dict(kv.split("=", 1) for kv in client._client._sync.config.config_overrides)
        assert overrides["features.default_mode_request_user_input"] == "false"
        assert overrides["memories.use_memories"] == "false"
        assert overrides["memories.generate_memories"] == "false"
    finally:
        await adapter.close()


@pytest.mark.parametrize("project_id", [None, "test-project"])
async def test_codex_thread_project_preserves_start_options(monkeypatch, tmp_path, project_id):
    from unittest.mock import AsyncMock
    from openai_codex import AsyncCodex

    client = AsyncCodex()
    monkeypatch.setattr(client, "_ensure_initialized", AsyncMock())
    start = AsyncMock(return_value=SimpleNamespace(thread=SimpleNamespace(id="created")))
    monkeypatch.setattr(client._client, "thread_start", start)
    adapter = CodexAdapter(CodexAdapterSettings(
        model="configured-model", sandbox="full-access", approval_mode="never",
        base_instructions="private role", project_id=project_id))
    adapter._client = client
    native = await adapter.create_session("source", str(tmp_path))
    assert native.native_session_id == "created"
    await adapter.resume_session(native)
    start.assert_awaited_once()
    params = start.await_args.args[0]
    if not isinstance(params, dict):
        params = params.model_dump(by_alias=True, exclude_none=True, mode="json")
    expected = dict(cwd=str(tmp_path), model="configured-model", sandbox="danger-full-access",
                    approvalPolicy="never", baseInstructions="private role")
    if project_id:
        expected["projectId"] = project_id
    assert params == expected
    await adapter.close()


async def test_codex_stream_collects_delta_and_final_result() -> None:
    from openai_codex.generated.v2_all import (
        AgentMessageDeltaNotification,
        AgentMessageThreadItem,
        ItemCompletedNotification,
        MessagePhase,
        ThreadItem,
        Turn,
        TurnCompletedNotification,
        TurnStatus,
    )
    from openai_codex.models import Notification

    message = AgentMessageThreadItem(
        id="item-1",
        text="final",
        phase=MessagePhase.final_answer,
        type="agentMessage",
    )
    item = ThreadItem(root=message)
    completed = Turn(id="turn-1", items=[], status=TurnStatus.completed)
    events = (
        Notification(
            method="future/agent-message-delta",
            payload=AgentMessageDeltaNotification(
                delta="fin",
                itemId="item-1",
                threadId="thread-1",
                turnId="turn-1",
            ),
        ),
        Notification(
            method="future/item-completed",
            payload=ItemCompletedNotification(
                completedAtMs=1,
                item=item,
                threadId="thread-1",
                turnId="turn-1",
            ),
        ),
        Notification(
            method="future/turn-completed",
            payload=TurnCompletedNotification(
                threadId="thread-1",
                turn=completed,
            ),
        ),
    )

    class Turn:
        id = "turn-1"

        async def stream(self):
            for event in events:
                yield event

    deltas = []

    async def capture(delta: str) -> None:
        deltas.append(delta)

    result = await CodexAdapter._run_stream(Turn(), capture)

    assert deltas == ["fin"]
    assert result.final_response == "final"


async def test_codex_capacity_error_falls_back_and_remembers_model() -> None:
    selected_models = []

    class Turn:
        def __init__(self, model: str | None) -> None:
            self.id = f"turn-{len(selected_models)}"
            self.model = model

        async def run(self):
            if self.model == "gpt-5.6-sol":
                raise RuntimeError(
                    "Selected model is at capacity. Please try a different model."
                )
            return SimpleNamespace(items=[])

    class Thread:
        id = "thread-1"

        async def turn(self, _prompt: str, *, model: str | None = None, effort=None):
            assert effort == "medium"
            selected_models.append(model)
            return Turn(model)

    adapter = CodexAdapter(
        CodexAdapterSettings(
            model="gpt-5.6-sol",
            fallback_models=("gpt-5.6-terra", "gpt-5.6-luna"),
        )
    )
    adapter._threads["thread-1"] = Thread()
    incoming = UnifiedMessage(
        channel="wechat",
        channel_account_id="bot",
        conversation_id="friend",
        conversation_type=ConversationType.PRIVATE,
        sender_id="user",
        message_id="message-1",
        content="hello",
    )
    request = AgentRequest(
        "hello", AgentContext("", (), incoming), "job-1"
    )
    native = NativeSession(
        "native-1", "session-1", "codex", "thread-1", "."
    )

    await adapter.run(native, request)
    await adapter.run(native, request)

    assert selected_models == [
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-terra",
    ]


async def test_codex_non_capacity_error_does_not_switch_model() -> None:
    selected_models = []

    class Turn:
        id = "turn-1"

        async def run(self):
            raise RuntimeError("authentication failed")

    class Thread:
        id = "thread-1"

        async def turn(self, _prompt: str, *, model: str | None = None, effort=None):
            assert effort == "medium"
            selected_models.append(model)
            return Turn()

    adapter = CodexAdapter(
        CodexAdapterSettings(
            model="gpt-5.6-sol", fallback_models=("gpt-5.6-terra",)
        )
    )
    adapter._threads["thread-1"] = Thread()
    incoming = UnifiedMessage(
        channel="wechat",
        channel_account_id="bot",
        conversation_id="friend",
        conversation_type=ConversationType.PRIVATE,
        sender_id="user",
        message_id="message-1",
        content="hello",
    )
    request = AgentRequest(
        "hello", AgentContext("", (), incoming), "job-1"
    )
    native = NativeSession(
        "native-1", "session-1", "codex", "thread-1", "."
    )

    with pytest.raises(RuntimeError, match="authentication failed"):
        await adapter.run(native, request)

    assert selected_models == ["gpt-5.6-sol"]


async def test_codex_resume_unarchives_archived_session() -> None:
    calls = []

    class Client:
        async def thread_resume(self, thread_id: str, **_kwargs):
            calls.append(("resume", thread_id))
            if len(calls) == 1:
                raise RuntimeError(
                    f"JSON-RPC error -32600: session {thread_id} is archived"
                )
            return SimpleNamespace(id=thread_id)

        async def thread_unarchive(self, thread_id: str):
            calls.append(("unarchive", thread_id))
            return SimpleNamespace(id=thread_id)

    adapter = CodexAdapter()
    client = Client()

    async def get_client():
        return client

    adapter._get_client = get_client
    adapter._sdk_options = lambda: {}
    native = NativeSession("native-1", "session-1", "codex", "thread-1", ".")

    await adapter.resume_session(native)

    assert calls == [
        ("resume", "thread-1"),
        ("unarchive", "thread-1"),
        ("resume", "thread-1"),
    ]
    assert adapter._threads["thread-1"].id == "thread-1"


@pytest.mark.parametrize("existing_session", [False, True])
async def test_codex_passes_images_and_medium_effort_to_new_or_resumed_threads(tmp_path: Path, existing_session) -> None:
    from openai_codex import LocalImageInput, TextInput

    captured = []

    class Turn:
        id = "turn-image"

        async def run(self):
            return SimpleNamespace(items=[])

    class Thread:
        id = "thread-image"

        async def turn(self, value, *, model=None, effort=None):
            assert effort == "medium"
            captured.append(value)
            return Turn()

    class Client:
        async def thread_start(self, **_kwargs):
            assert not existing_session
            return Thread()

        async def thread_resume(self, thread_id, **_kwargs):
            assert existing_session and thread_id == "thread-image"
            return Thread()

    image = tmp_path / "incoming.png"
    image.write_bytes(b"png")
    incoming = UnifiedMessage(
        "wechat",
        "bot",
        "friend",
        ConversationType.PRIVATE,
        "user",
        "image-message",
        "图片内容是什么",
    )
    request = AgentRequest(
        "图片内容是什么",
        AgentContext("", (), incoming),
        "job-image",
        input_attachments=(Attachment("image", path=str(image)), Attachment("file", "表单.pdf", "0.pdf")),
    )
    adapter = CodexAdapter()
    adapter._client = Client()
    if existing_session:
        native = NativeSession(
            "native-image", "session-image", "codex", "thread-image", str(tmp_path)
        )
    else:
        native = await adapter.create_session("session-image", str(tmp_path))

    await adapter.run(native, request)

    assert len(captured[0]) == 2
    assert isinstance(captured[0][0], TextInput) and captured[0][0].text == "图片内容是什么"
    assert isinstance(captured[0][1], LocalImageInput)
    assert captured[0][1].path == str(image)
