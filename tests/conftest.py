"""Reusable configuration and offline service fixtures."""
from types import SimpleNamespace

import pytest
import yaml

from agent_bridge.models import ProviderRun
from agent_bridge.relay.daily import DailyBriefing
from agent_bridge.relay.history import MessageHistory
from agent_bridge.relay.service import Service
from agent_bridge.relay.sessions import Sessions
from agent_bridge.relay.settings import load
from tests.helpers import Adapter, Sender


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("WECOM_BOT_ID", "test-id")
    monkeypatch.setenv("WECOM_BOT_SECRET", "test-secret")
    data = dict(personal_wechat_send=False, account="test-account", working_directory=".",
                aibot={}, discover_groups=False,
                sources=[dict(conversation="wxid_test", label="测试来源")])
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path, data


@pytest.fixture
def service(config):
    settings = load(config[0])
    sessions = Sessions(settings.state_dir / "sessions.json", settings.account)
    service = Service(settings, sessions, Adapter(), Sender())
    service.sources = {"wxid_test": settings.sources[0]}
    service.self_id = "wxid_self"
    return service


@pytest.fixture
def daily(config):
    path, raw = config
    raw['sources'].append(dict(conversation='ilink:first:peer', label='张三 iLink', ilink_account='first'))
    raw['daily_briefing'] = dict(recipients=['ilink:first:peer'])
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding='utf8')
    settings = load(path)
    history = MessageHistory(settings.state_dir / 'messages.jsonl', settings.account)
    adapter = Adapter()
    async def run(native, request):
        adapter.calls.append((native, request))
        return ProviderRun((), SimpleNamespace(final_response='简报正文'), native.native_session_id)
    adapter.run = run
    briefing = DailyBriefing(settings, adapter)
    briefing.initialize(history.header['recorded_at'])
    return briefing, history, adapter


@pytest.fixture
def daily_service(service, daily):
    from unittest.mock import AsyncMock
    service.daily, _, _ = daily
    service.settings = service.daily.settings
    service.sources = {s.conversation: s for s in service.settings.sources}
    service.ilinks['first'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    return service
