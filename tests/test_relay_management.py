import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from agent_bridge.relay.accounts import Accounts
from agent_bridge.relay.aibot import BotSender
from agent_bridge.relay.management import command, discover, incoming
from agent_bridge.relay.settings import BotSettings, Source
from tests.test_relay import config, service, event
from tests.test_relay_aibot import Client
from tests.test_relay_followup import frame


def setup(service, tmp_path):
    path = tmp_path / 'accounts.yaml'
    path.write_text(yaml.safe_dump({'people': [dict(name='员工', wechat_id='wxid_test', wecom_userid='employee')]}), encoding='utf-8')
    service.settings = replace(service.settings, accounts_file=path, aibot=BotSettings('destination'))
    service.accounts = Accounts(path)
    service.bot = BotSender(service.settings.aibot, Client(ack={'errcode': 0}))
    service.bot.ready = True
    return path


async def test_wecom_private_auto_source_merge_and_reply_to_sender(service, tmp_path):
    setup(service, tmp_path)
    f = frame(chattype='single', chatid='', quote=None, text={'content': '你好。'})
    service.ingest_wecom(f)
    service.ingest_wecom(f)
    await service.handle(await service.next_event())
    assert len(service.adapter.calls) == 1
    req = service.adapter.calls[0][1]
    assert req.prompt == '你好。' and req.transport_instructions == ''
    assert service.bot.client.calls[0][0] == 'operator'
    raw = yaml.safe_load(service.settings.config_path.read_text(encoding='utf-8'))
    assert any(s['conversation'] == 'wecom:operator' for s in raw['sources'])
    assert service.sessions.get('wecom:operator') == 'test-thread'


async def test_wechat_private_routes_to_mapping_and_never_group_when_missing(service, tmp_path):
    path = setup(service, tmp_path)
    await service.handle(event(service))
    assert service.bot.client.calls[0][0] == 'employee'
    path.write_text('people: []', encoding='utf-8')
    await service.handle(event(service, local_id=2))
    assert len(service.bot.client.calls) == 1


async def test_self_bind_validates_known_identity_and_conflicts(service, tmp_path):
    path = setup(service, tmp_path)
    data = yaml.safe_load(path.read_text())
    data['people'][0]['wecom_userid'] = ''
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    service.accounts.bind('wxid_test', 'new-user')
    assert service.accounts.destination('wxid_test') == 'new-user'
    with pytest.raises(ValueError): service.accounts.bind('wxid_test', 'other-user')
    with pytest.raises(ValueError): service.accounts.bind('unknown', 'other-user')


async def test_quoted_new_group_prompt_persists_and_enables_without_model(service, tmp_path):
    setup(service, tmp_path)
    service.discovered_groups['123@chatroom'] = '新群'
    service.listener = SimpleNamespace(add_listener=lambda *args: None)
    f = frame(text={'content': '@机器人 /prompt set <DP>\n精简回答'},
              quote={'msgtype': 'text', 'text': {'content': '发现微信群：新群\n来源ID：123@chatroom\n说明'}})
    e = incoming(service, f)
    await command(service, e)
    assert not service.adapter.calls
    assert service.sources['123@chatroom'].instructions == '<DP>\n精简回答'
    assert service.bot.client.calls[0][0] == 'destination'
    raw = yaml.safe_load(service.settings.config_path.read_text(encoding='utf-8'))
    assert next(s for s in raw['sources'] if s['conversation'] == '123@chatroom')['prefix'] == '/ai'


def test_group_commands_ignore_other_groups_and_unknown_quotes(service, tmp_path):
    setup(service, tmp_path)
    assert incoming(service, frame(chatid='other', text={'content': '@机器人 /sources'})) is None
    assert incoming(service, frame(text={'content': '/sources'})) is None
    e = incoming(service, frame(text={'content': '@机器人 /prompt wrong'},
        quote={'text': {'content': '来源ID：unknown@chatroom'}}))
    assert e[1] == ''


def test_defaults_are_separate_and_override_expands_matching_default(service):
    service.settings = replace(service.settings, instructions='群', private_instructions='私')
    service.injected_adapter = None
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], instructions='<DP>具体')
    service.sources['g@chatroom'] = Source('g@chatroom', '群', instructions='<DPG>具体')
    service.sources['ilink:p'] = Source('ilink:p', 'iLink')
    service.sources['wecom:p'] = Source('wecom:p', '企微')
    assert service.adapter_for('wxid_test').settings.base_instructions == '私具体'
    assert service.adapter_for('g@chatroom').settings.base_instructions == '群具体'
    assert service.adapter_for('ilink:p').settings.base_instructions == '私'
    assert service.adapter_for('wecom:p').settings.base_instructions == '私'


async def test_discovery_announces_once_and_keeps_group_disabled(service, tmp_path):
    setup(service, tmp_path)
    service.deliver = AsyncMock(return_value='sent')
    db = SimpleNamespace(get_groups=lambda: [{'username': 'g@chatroom', 'name': '新群'}])
    for _ in range(2):
        task = asyncio.create_task(discover(service, db))
        for _ in range(100):
            await asyncio.sleep(.005)
            if (service.settings.state_dir / 'groups.json').exists(): break
        await asyncio.sleep(.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert service.deliver.await_count == 1
    assert 'g@chatroom' not in service.sources


async def test_busy_reply_is_explicit_and_does_not_expose_raw_error(service):
    service.adapter.error = RuntimeError('thread secret already has an active writer')
    await service.handle(event(service))
    assert len(service.sender.calls) == 1
    text = service.sender.calls[0][1]
    assert '占用' in text and 'secret' not in text


async def test_unknown_quoted_reset_returns_error_without_resetting_other_source(service, tmp_path):
    setup(service, tmp_path)
    service.discovered_groups['new@chatroom'] = '待接入群'
    service.ingest_wecom(frame(text={'content': '@机器人 /new'},
        quote={'text': {'content': '来源ID：new@chatroom'}}))
    await service.handle(await service.next_event())
    assert not service.reset_tasks and not service.adapter.calls
    assert '请引用' in service.bot.client.calls[0][1]['markdown']['content']


@pytest.mark.parametrize('argument', ['set', '旧式正文'])
async def test_invalid_prompt_set_does_not_enable_group(service, tmp_path, argument):
    setup(service, tmp_path)
    service.discovered_groups['new@chatroom'] = '待接入群'
    e = incoming(service, frame(text={'content': '@机器人 /prompt ' + argument},
        quote={'text': {'content': '来源ID：new@chatroom'}}))
    await command(service, e)
    assert 'new@chatroom' not in service.sources
    assert '/prompt set 内容' in service.bot.client.calls[0][1]['markdown']['content']
