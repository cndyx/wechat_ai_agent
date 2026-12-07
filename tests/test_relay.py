"""Offline relay contracts: no WeChat access, no model or network calls."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest
import yaml

from agent_bridge.models import NativeSession, ProviderRun
from agent_bridge.relay import __main__ as entry
from agent_bridge.relay.service import Service, accept, resolve_sources
from agent_bridge.relay.settings import Settings, Source, BotSettings, load
from agent_bridge.relay.sessions import Sessions
from agent_bridge.relay.text import split_text



@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("WECOM_BOT_ID", "test-id")
    monkeypatch.setenv("WECOM_BOT_SECRET", "test-secret")
    data = dict(personal_wechat_send=False, account="test-account", working_directory=".",
                aibot={"chat_id": "test-group"}, discover_groups=False,
                sources=[dict(conversation="wxid_test", label="测试来源")])
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path, data


def raw(**changes):
    return dict(dict(username="wxid_test", sender_username="wxid_test", type="文本",
                     content="你好", shard="message_0", sort_seq=123, local_id=1), **changes)


def test_config_and_safe_cli_check(config, monkeypatch, capsys):
    path, _ = config
    settings = load(path)
    assert settings.instructions and settings.sources[0].label == "测试来源"
    monkeypatch.setattr(sys, "argv", ["relay", "--config", str(path), "check"])
    assert entry.main() == 0
    assert "No WeChat access" in capsys.readouterr().out
    assert not settings.state_dir.exists()


@pytest.mark.parametrize("patch", [dict(personal_wechat_send=True), dict(account="REPLACE_ME"),
    dict(unknown=True), dict(sources=[]), dict(timeout=0), dict(working_directory="missing")])
def test_bad_config_rejected(config, patch):
    path, data = config
    data.update(patch)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load(path)


@pytest.mark.parametrize("patch", [dict(label="中" * 81), dict(label="a\nb"),
    dict(session_id=123), dict(conversation="test@chatroom"), dict(prefix=5)])
def test_bad_source_rejected(config, patch):
    path, data = config
    data["sources"][0].update(patch)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load(path)




def test_allowlist_self_filter_and_stable_identity():
    source = Source("wxid_test", "测试")
    sources = {source.conversation: source}
    event = accept(raw(), sources, "wxid_self", "account")
    assert event == accept(raw(), sources, "wxid_self", "account")
    assert event[0] != accept(raw(shard="message_1"), sources, "wxid_self", "account")[0]
    for change in [dict(sender_username="wxid_self"), dict(sender_username=""), dict(is_self=True),
                   dict(username="wxid_other"), dict(type="系统")]:
        assert accept(raw(**change), sources, "wxid_self", "account") is None
    with pytest.raises(ValueError):
        accept(raw(sort_seq=None), sources, "wxid_self", "account")


def test_group_prefix_and_contact_resolution():
    group = Source("群名", "群", prefix="/ai")
    db = SimpleNamespace(search_contact=lambda name: [dict(username="test@chatroom", nick_name=name)])
    sources = resolve_sources(db, (group,))
    assert accept(raw(username="test@chatroom"), sources, "self", "a")[2]["context_only"]
    event = accept(raw(username="test@chatroom", content="wxid_test:\n/ai 你好"), sources, "self", "a")
    assert event[2]["content"] == "你好"
    with pytest.raises(ValueError):
        resolve_sources(db, (Source("群名", "群"),))
    with pytest.raises(ValueError):
        resolve_sources(db, (group, Source("test@chatroom", "群", "/ai")))
    db.search_contact = lambda name: [dict(username="a", nick_name=name), dict(username="b", nick_name=name)]
    with pytest.raises(ValueError):
        resolve_sources(db, (group,))


def test_utf8_chunks_roundtrip():
    text = "你好😀abc\n" * 3000
    parts = split_text(text)
    assert "".join(parts) == text
    assert all(len(part.encode()) <= 1800 for part in parts)








def test_only_session_bindings_survive_restart(tmp_path):
    path = tmp_path / "sessions.json"
    sessions = Sessions(path, "test-account")
    sessions.bind("wxid_test", "thread-id")
    assert Sessions(path, "test-account").get("wxid_test") == "thread-id"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "account": "test-account", "sessions": {"wxid_test": "thread-id"}}
    with pytest.raises(ValueError):
        Sessions(path, "another-account")


class Adapter:
    def __init__(self, error=None):
        self.created, self.calls, self.error = [], [], error

    async def create_session(self, key, cwd):
        self.created.append(key)
        return NativeSession(key, key, "codex", "test-thread", cwd)

    async def run(self, native, request, on_progress=None):
        self.calls.append((native, request))
        if self.error:
            raise self.error
        return ProviderRun((), SimpleNamespace(final_response="回答"), native.native_session_id)


class Sender:
    def __init__(self, status="sent"):
        self.calls, self.status = [], status

    async def start(self): pass

    def on_text(self, callback): pass

    def close(self): pass

    async def send(self, text, route="test-group"):
        self.calls.append((route, text))
        return self.status, None


@pytest.fixture
def service(config):
    settings = load(config[0])
    sessions = Sessions(settings.state_dir / "sessions.json", settings.account)
    service = Service(settings, sessions, Adapter(), Sender())
    service.sources = {"wxid_test": settings.sources[0]}
    service.self_id = "wxid_self"
    return service


def personal_event(service, **changes):
    return accept(raw(**changes), service.sources, service.self_id, service.settings.account)


def event(service, **changes):
    # Shared worker contracts use a replying transport. Database ingress is tested
    # with personal_event and must never trigger a model response on its own.
    value = personal_event(service, **changes)
    value[2].update(origin='wecom_private', reply_target='test-group')
    return value


async def test_direct_reply_and_persistent_session(service):
    await service.handle(event(service))
    assert service.adapter.calls[0][1].prompt == "你好"
    assert service.bot.calls[0][0] == "test-group"
    assert service.bot.calls[0][1].startswith("来源：测试来源\n任务：")
    restored = Sessions(service.sessions.path, service.settings.account)
    assert restored.get("wxid_test") == "test-thread"
    restarted = Service(service.settings, restored, Adapter(), Sender())
    restarted.sources = service.sources
    await restarted.handle(event(service, local_id=2, sort_seq=124))
    assert restarted.adapter.created == []
    assert restarted.adapter.calls[0][0].native_session_id == "test-thread"
    assert list(service.settings.state_dir.iterdir()) == [service.sessions.path]
    assert restarted.pending.empty()


@pytest.mark.parametrize("kind", ["视频", "语音"])
async def test_media_never_faked_as_model_input(service, kind):
    await service.handle(event(service, type=kind))
    assert service.adapter.calls == []
    assert "未读取或解析" in service.bot.calls[0][1]


@pytest.mark.parametrize("error", [RuntimeError("secret-token"), asyncio.TimeoutError()])
async def test_agent_failure_only_logs_and_does_not_send(service, caplog, error):
    service.adapter.error = error
    await service.handle(event(service))
    assert service.bot.calls == []
    assert "Reply failed" in caplog.text and "secret-token" not in caplog.text
    assert service.sessions.get("wxid_test") is None
    assert not service.sessions.path.exists()


@pytest.mark.parametrize("status", ["failed", "unknown"])
async def test_no_retry_or_remaining_fragments_on_delivery_failure(service, caplog, status):
    service.bot.status = status
    async def long_reply(*args, **kwargs):
        return ProviderRun((), SimpleNamespace(final_response="长回复" * 1000), "test-thread")
    service.adapter.run = long_reply
    with caplog.at_level("INFO"):
        await service.handle(event(service))
    assert len(service.bot.calls) == 1
    assert f"status={status}" in caplog.text
    assert len(service.bot.calls[0][1].encode()) <= 1800
    assert not list(service.settings.state_dir.glob("*.db"))


async def test_receive_handoff_is_memory_only(service):
    service.loop = asyncio.get_running_loop()
    service.ingest(raw(), None)
    await asyncio.sleep(0)
    received = await service.next_event()
    assert service.pending.empty() and not service.private_buffers
    assert received[2].pop("received_at") > 0
    assert received == personal_event(service)
    assert not service.settings.state_dir.exists()


async def test_listener_startup_handoff_and_shutdown(service, monkeypatch):
    from agent_bridge.channels import wechat_database
    from types import ModuleType
    seen = []
    handled = asyncio.Event()
    monkeypatch.setattr("agent_bridge.relay.service.PRIVATE_MERGE_SECONDS", .01)
    db = SimpleNamespace(get_self_info=lambda: {"username": "wxid_self"})
    monkeypatch.setattr(wechat_database, "open_wechat_database", lambda account: db)

    class Listener:
        def __init__(self, db, **kwargs):
            assert kwargs["watermark_file"].endswith("listener-watermark.json")
            assert kwargs["persist_interval"] == 0

        def add_listener(self, source, callback):
            seen.append(source)
            self.callback = callback

        def save_watermark(self, force):
            assert force

        def start(self):
            self.callback(raw(), self)

        def stop(self):
            seen.append("stopped")

    module = ModuleType("wechatauto.db")
    module.Listener = Listener
    monkeypatch.setitem(sys.modules, "wechatauto.db", module)
    async def handle(received):
        received[2].pop("received_at")
        assert received == personal_event(service)
        handled.set()
    async def close():
        seen.append("closed")
    service.handle, service.adapter.close = handle, close
    task = asyncio.create_task(service.run())
    try:
        await asyncio.wait_for(handled.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert seen == ["wxid_test", "stopped", "closed"]


def test_instance_lock_excludes_second_process(tmp_path):
    path = tmp_path / "relay.lock"
    with entry.InstanceLock(path):
        with pytest.raises(RuntimeError):
            with entry.InstanceLock(path):
                pytest.fail("second lock unexpectedly acquired")
    with entry.InstanceLock(path):
        pass




def test_fresh_relay_never_loads_personal_sender_or_creates_message_store(tmp_path):
    import subprocess
    code = """
import sys
from pathlib import Path
from agent_bridge.relay.service import Service
from agent_bridge.relay.settings import Settings, Source, BotSettings
from agent_bridge.relay.sessions import Sessions
path = Path(sys.argv[1])
sessions = Sessions(path / 'sessions.json', 'test')
service = Service(Settings('test', path, path, (Source('wxid_test', 'test'),), aibot=BotSettings('test-group')), sessions)
assert service.adapter.settings.approval_mode == 'never'
from openai_codex._approval_mode import _approval_mode_settings
assert service.adapter._sdk_options()['sandbox'].value == 'full-access'
assert _approval_mode_settings(service.adapter._sdk_options()['approval_mode'])[0].root.value == 'never'
assert 'agent_bridge.channels.wechat' not in sys.modules
assert 'agent_bridge.runtime.sender' not in sys.modules
assert not any(n.startswith(('PySide6', 'uiautomation', 'wechatauto')) for n in sys.modules)
assert service.adapter._client is None
assert not list(path.iterdir())
"""
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_removed_webhook_configuration_is_rejected(config):
    path, data = config
    data['sources'][0]['webhook_env'] = 'OLD_WEBHOOK'
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    with pytest.raises(ValueError, match='Invalid source'): load(path)
    del data['sources'][0]['webhook_env']
    del data['aibot']
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    with pytest.raises(ValueError, match='aibot'): load(path)
