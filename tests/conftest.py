"""Reusable configuration and offline service fixtures."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from agent_bridge.models import ProviderRun
from agent_bridge.relay.daily import DailyBriefing
from agent_bridge.relay.history import MessageHistory
from agent_bridge.relay.service import Service
from agent_bridge.relay.sessions import Sessions
from agent_bridge.relay.settings import BotSettings, DailySettings, load
from tests.helpers import Adapter, Sender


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
    settings = load(config[0])
    settings = replace(settings, aibot=BotSettings('target'),
        daily_briefing=DailySettings(config[0].parent))
    history = MessageHistory(settings.state_dir / 'messages.jsonl', settings.account)
    adapter = Adapter()
    async def run(native, request):
        adapter.calls.append((native, request))
        return ProviderRun((), SimpleNamespace(final_response='简报正文'), native.native_session_id)
    adapter.run = run
    briefing = DailyBriefing(settings, adapter)
    briefing.initialize(history.header['recorded_at'])
    return briefing, history, adapter
