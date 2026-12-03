"""Offline relay contracts: no WeChat access, no model or network calls."""
import asyncio
import io
import json
import sys
import urllib.error
from types import SimpleNamespace

import pytest
import yaml

from agent_bridge.models import NativeSession, ProviderRun
from agent_bridge.relay import __main__ as entry
from agent_bridge.relay.service import Service, accept, resolve_sources
from agent_bridge.relay.settings import Settings, Source, load, webhook_url
from agent_bridge.relay.store import Store
from agent_bridge.relay.wecom import NoRedirect, WeComSender, split_text

URL = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=offline-test-only"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_WEBHOOK", URL)
    data = dict(personal_wechat_send=False, account="test-account", working_directory=".",
                sources=[dict(conversation="wxid_test", label="测试来源", webhook_env="TEST_WEBHOOK")])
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


@pytest.mark.parametrize("url", ["", URL.replace("https:", "http:"),
    URL.replace("qyapi.weixin.qq.com", "example.org"), URL + "&key=second", URL + "#secret", URL + "&other=",
    URL.replace("/send?", "/upload_media?"), URL.replace("qyapi", "user:secret@qyapi")])
def test_webhook_origin_and_secret_validation(monkeypatch, url):
    monkeypatch.setenv("TEST_WEBHOOK", url)
    with pytest.raises(ValueError) as error:
        webhook_url("TEST_WEBHOOK")
    assert "secret" not in str(error.value) and "offline-test-only" not in str(error.value)


def test_allowlist_self_filter_and_stable_identity():
    source = Source("wxid_test", "测试", "TEST_WEBHOOK")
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
    group = Source("群名", "群", "TEST_WEBHOOK", prefix="/ai")
    db = SimpleNamespace(search_contact=lambda name: [dict(username="test@chatroom", nick_name=name)])
    sources = resolve_sources(db, (group,))
    assert accept(raw(username="test@chatroom"), sources, "self", "a") is None
    event = accept(raw(username="test@chatroom", content="wxid_test:\n/ai 你好"), sources, "self", "a")
    assert event[2]["content"] == "你好"
    with pytest.raises(ValueError):
        resolve_sources(db, (Source("群名", "群", "TEST_WEBHOOK"),))
    with pytest.raises(ValueError):
        resolve_sources(db, (group, Source("test@chatroom", "群", "TEST_WEBHOOK", "/ai")))
    db.search_contact = lambda name: [dict(username="a", nick_name=name), dict(username="b", nick_name=name)]
    with pytest.raises(ValueError):
        resolve_sources(db, (group,))


def test_utf8_chunks_roundtrip():
    text = "你好😀abc\n" * 3000
    parts = split_text(text)
    assert "".join(parts) == text
    assert all(len(part.encode()) <= 1800 for part in parts)


class Opener:
    def __init__(self, response=b'{"errcode":0}'):
        self.response, self.requests = response, []

    def open(self, request, timeout):
        self.requests.append(request)
        if isinstance(self.response, Exception):
            raise self.response
        return io.BytesIO(self.response)


@pytest.mark.parametrize("response,status", [(b'{"errcode":0}', "sent"),
    (b'{"errcode":40014,"errmsg":"secret"}', "failed"), (b'{"errcode":45009}', "retry"),
    (b'{"errcode":false}', "unknown"), (b'[]', "unknown"), (b'invalid', "unknown"),
    (TimeoutError("secret"), "unknown")])
def test_delivery_acknowledgment(config, response, status):
    opener = Opener(response)
    result = WeComSender(opener).send("TEST_WEBHOOK", "回复")
    assert result[0] == status and "secret" not in str(result)
    assert opener.requests[0].full_url == URL
    assert json.loads(opener.requests[0].data) == {"msgtype": "text", "text": {"content": "回复"}}


@pytest.mark.parametrize("code,status", [(302, "failed"), (400, "failed"), (429, "retry"), (500, "unknown")])
def test_http_failures_and_no_redirect(config, code, status):
    error = urllib.error.HTTPError(URL, code, "secret", {}, None)
    assert WeComSender(Opener(error)).send("TEST_WEBHOOK", "hi")[0] == status
    assert NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example") is None


def test_durable_recovery_dedup_and_unknown_delivery(tmp_path):
    path = tmp_path / "queue.db"
    store = Store(path)
    store.enqueue("a", "source", {"content": "test"})
    store.enqueue("a", "source", {"content": "duplicate"})
    event = store.next_inbox()
    store.bind("source", "native-id")
    store.close()
    store = Store(path)
    assert store.native("source") == "native-id"
    assert store.next_inbox()["id"] == "a"
    store.finish(event, "TEST_WEBHOOK", ["reply"])
    store.next_outbox()
    store.close()
    store = Store(path)
    assert store.counts() == {"inbox": {"done": 1}, "outbox": {"unknown": 1}}
    assert store.next_outbox() is None
    store.close()


class Adapter:
    def __init__(self, error=None):
        self.created, self.calls, self.error = [], [], error

    async def create_session(self, key, cwd):
        self.created.append(key)
        return NativeSession(key, key, "codex", "test-thread", cwd)

    async def run(self, native, request):
        self.calls.append((native, request))
        if self.error:
            raise self.error
        return ProviderRun((), SimpleNamespace(final_response="回答😀" * 1000), native.native_session_id)


class Sender:
    def __init__(self, status="sent"):
        self.calls, self.status = [], status

    def send(self, route, text):
        self.calls.append((route, text))
        return self.status, None


@pytest.fixture
def service(config):
    settings = load(config[0])
    store = Store(settings.state_dir / "relay.db")
    service = Service(settings, store, Adapter(), Sender())
    service.sources = {"wxid_test": settings.sources[0]}
    service.self_id = "wxid_self"
    yield service
    store.close()


async def test_text_to_wecom_and_resume_binding(service):
    service.ingest(raw(), None)
    service.ingest(raw(), None)
    assert await service.process_one()
    assert not await service.process_one()
    assert service.adapter.calls[0][1].prompt == "你好"
    assert service.adapter.calls[0][1].input_attachments == ()
    assert service.store.native("wxid_test") == "test-thread"
    assert await service.deliver_one()
    assert service.sender.calls[0][0] == "TEST_WEBHOOK"
    assert service.sender.calls[0][1].startswith("来源：测试来源\n任务：")
    assert all(len(row[0].encode()) <= 1800 for row in service.store.db.execute("SELECT text FROM outbox"))
    assert not await service.deliver_one()  # Pacing across split messages.
    service.ingest(raw(local_id=2, sort_seq=124), None)
    await service.process_one()
    assert service.adapter.created == ["wxid_test"]
    assert service.adapter.calls[-1][0].native_session_id == "test-thread"


@pytest.mark.parametrize("kind", ["图片", "文件", "视频", "语音"])
async def test_media_never_faked_as_model_input(service, kind):
    service.ingest(raw(type=kind), None)
    await service.process_one()
    await service.deliver_one()
    assert service.adapter.calls == []
    assert "未读取或解析" in service.sender.calls[0][1]


async def test_agent_failure_is_sanitized(service, caplog):
    service.adapter.error = RuntimeError("secret-token-and-private-body")
    service.ingest(raw(), None)
    await service.process_one()
    await service.deliver_one()
    assert "处理失败" in service.sender.calls[0][1]
    assert "secret-token" not in caplog.text + service.sender.calls[0][1]


async def test_removed_source_and_route(service):
    service.ingest(raw(), None)
    service.sources.clear()
    await service.process_one()
    assert not service.adapter.calls
    assert service.store.counts()["outbox"] == {}
    service.store.enqueue("old", "wxid_test", {})
    service.store.finish({"id": "old"}, "REMOVED", ["don't send"])
    await service.deliver_one()
    assert not service.sender.calls
    assert service.store.counts()["outbox"] == {"failed": 1}


async def test_retry_is_bounded(service, monkeypatch):
    service.sender.status = "retry"
    service.store.enqueue("retry", "wxid_test", {})
    service.store.finish({"id": "retry"}, "TEST_WEBHOOK", ["reply"])
    now = [1000.0]
    monkeypatch.setattr("agent_bridge.relay.store.time.time", lambda: now[0])
    for _ in range(3):
        assert await service.deliver_one()
        now[0] += 61
    assert service.store.counts()["outbox"] == {"failed": 1}
    assert not await service.deliver_one()
    assert len(service.sender.calls) == 3


def test_persistence_error_halts_ingress(service, monkeypatch):
    def fail(*args):
        raise OSError("sensitive path")
    monkeypatch.setattr(service.store, "enqueue", fail)
    with pytest.raises(RuntimeError, match="persistence failed"):
        service.ingest(raw(), None)
    assert service.fatal.is_set()


def test_instance_lock_excludes_second_process(tmp_path):
    path = tmp_path / "relay.lock"
    with entry.InstanceLock(path):
        with pytest.raises(RuntimeError):
            with entry.InstanceLock(path):
                pytest.fail("second lock unexpectedly acquired")
    with entry.InstanceLock(path):
        pass


def test_status_does_not_recover_live_sending(service, config, monkeypatch):
    service.store.enqueue("inflight", "wxid_test", {})
    service.store.finish({"id": "inflight"}, "TEST_WEBHOOK", ["reply"])
    service.store.next_outbox()
    monkeypatch.setattr(sys, "argv", ["relay", "--config", str(config[0]), "status"])
    assert entry.main() == 0
    assert service.store.counts()["outbox"] == {"sending": 1}


def test_original_run_entry_disabled(monkeypatch, capsys):
    from agent_bridge import cli
    monkeypatch.setattr(cli, "load_config", lambda *_: SimpleNamespace())
    monkeypatch.setattr(sys, "argv", ["agent-bridge", "run"])
    assert cli.main() == 2
    assert "disables the personal WeChat sender" in capsys.readouterr().err


def test_account_cannot_reuse_another_accounts_state(tmp_path):
    store = Store(tmp_path / "relay.db")
    try:
        store.ensure_account("account-a")
        store.ensure_account("account-a")
        with pytest.raises(ValueError):
            store.ensure_account("account-b")
    finally:
        store.close()


def test_failed_ingress_cannot_advance_upstream_watermark(service):
    from wechatauto.db import Listener
    from agent_bridge.relay.service import durable_listener
    listener = durable_listener(Listener, None, service.fatal, "")
    listener._commit_watermark("source", 1)
    assert listener.watermark["source"] == 1
    service.fatal.set()
    listener._commit_watermark("source", 2)
    assert listener.watermark["source"] == 1


async def test_startup_failure_monitor_stops_listener_and_adapter(service, monkeypatch):
    from agent_bridge.channels import wechat_database
    from types import ModuleType
    seen = []
    db = SimpleNamespace(get_self_info=lambda: {"username": "wxid_self"})
    monkeypatch.setattr(wechat_database, "open_wechat_database", lambda account: db)

    class Listener:
        def __init__(self, db, **kwargs):
            seen.append(kwargs["watermark_file"])

        def add_listener(self, source, callback):
            seen.append(source)

        def save_watermark(self, force):
            assert force

        def start(self):
            asyncio.get_running_loop().call_later(0.01, service.fatal.set)

        def stop(self):
            seen.append("stopped")

    module = ModuleType("wechatauto.db")
    module.Listener = Listener
    monkeypatch.setitem(sys.modules, "wechatauto.db", module)

    async def close():
        seen.append("closed")
    service.adapter.close = close
    with pytest.raises(RuntimeError, match="persistence error"):
        await asyncio.wait_for(service.run(), 2)
    assert seen[1:] == ["wxid_test", "stopped", "closed"]


def test_fresh_relay_import_never_loads_personal_sender_or_ui(tmp_path):
    import subprocess
    code = '''
import sys
from pathlib import Path
from agent_bridge.relay.service import Service
from agent_bridge.relay.settings import Settings, Source
from agent_bridge.relay.store import Store
store = Store(Path(sys.argv[1]) / 'test.db')
service = Service(Settings('test', Path(sys.argv[1]), Path(sys.argv[1]),
    (Source('wxid_test', 'test', 'TEST_WEBHOOK'),)), store)
assert service.adapter._sdk_options()['sandbox'].value == 'read-only'
assert service.adapter._sdk_options()['approval_mode'].value == 'deny_all'
assert 'agent_bridge.channels.wechat' not in sys.modules
assert 'agent_bridge.runtime.sender' not in sys.modules
assert not any(n.startswith(('PySide6', 'uiautomation', 'wechatauto')) for n in sys.modules)
assert service.adapter._client is None
store.close()
'''
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
