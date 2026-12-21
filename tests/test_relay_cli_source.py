"""CLI selection changes the executable while keeping the Codex provider and sessions."""
import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from agent_bridge.relay.backend import make_adapter
from agent_bridge.relay.service import Service
from agent_bridge.relay.settings import Source, check_source_update, load


def test_source_configuration(config):
    file, raw = config
    original = load(file)
    assert original.codex_cli_source == 'sdk'
    raw['codex_cli_source'] = 'desktop'
    file.write_text(yaml.safe_dump(raw), encoding='utf8')
    updated = load(file)
    assert updated.backend == original.backend == 'codex'
    assert make_adapter(updated).settings.cli_source == 'desktop'
    with pytest.raises(ValueError, match='重启'):
        check_source_update(original, updated)
    raw['codex_cli_source'] = 'unknown'
    file.write_text(yaml.safe_dump(raw), encoding='utf8')
    with pytest.raises(ValueError, match='CLI'):
        load(file)


@pytest.mark.parametrize('source', ['sdk', 'desktop'])
async def test_adapter_passes_selected_cli(service, monkeypatch, source):
    pytest.importorskip('openai_codex')
    monkeypatch.setattr('agent_bridge.agents.codex.resolve_codex_cli', lambda name: Path(name)/'codex.exe')
    adapter = make_adapter(replace(service.settings, codex_cli_source=source))
    client = await adapter._get_client()
    assert adapter.cli_path == Path(source)/'codex.exe'
    assert client._client._sync.config.codex_bin == str(adapter.cli_path)
    await adapter.close()
    assert adapter.cli_path is None


async def test_update_waits_for_idle_and_restores_bound_threads(service, monkeypatch):
    settings = replace(service.settings, codex_cli_source='desktop')
    relay = Service(settings, service.sessions, sender=service.bot)
    user = 'ilink:first:demo'
    relay.sources[user] = Source(user, '测试 iLink', ilink_account='first')
    relay.sessions.bind(user, 'original')
    relay.daily = SimpleNamespace(adapter=make_adapter(settings), state={'session_id': 'daily'})
    source = relay.adapter_for(user)
    adapters = [source, relay.daily.adapter, relay.health.windows.adapter]
    new = Path('latest/codex.exe')
    monkeypatch.setattr('agent_bridge.relay.service.resolve_codex_cli', lambda _: new)
    for adapter in adapters:
        assert adapter.settings.cli_source == 'desktop'
        adapter.cli_path = Path('old/codex.exe')
        adapter.close = AsyncMock()
        adapter.resume_session = AsyncMock()

    current = asyncio.current_task()
    relay.running_tasks[current] = user
    await relay.refresh_codex_cli()
    relay.running_tasks.clear()
    relay.reset_tasks[user] = current
    await relay.refresh_codex_cli()
    relay.reset_tasks.clear()
    relay.health.windows.task = current
    await relay.refresh_codex_cli()
    relay.health.windows.task = None
    assert not any(a.close.called for a in adapters)

    await relay.refresh_codex_cli()
    for adapter in adapters:
        adapter.close.assert_awaited_once()
        adapter.cli_path = new
    assert source.resume_session.await_args.args[0].native_session_id == 'original'
    assert relay.daily.adapter.resume_session.await_args.args[0].native_session_id == 'daily'
    assert relay.sessions.get(user) == 'original' and relay.cli_ready.is_set()
    await relay.refresh_codex_cli()
    assert source.close.await_count == 1


async def test_fixed_sdk_and_opencode_never_follow_desktop(service, monkeypatch):
    monkeypatch.setattr('agent_bridge.relay.service.resolve_codex_cli', lambda _: pytest.fail('unexpected check'))
    await service.refresh_codex_cli()
    service.settings = replace(service.settings, backend='opencode', codex_cli_source='desktop')
    await service.refresh_codex_cli()
