from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from agent_bridge.relay.settings import ADDED_PROMPT_LABELS, BRIDGE_PROTOCOL, AddedPrompts, load
from tests.helpers import group_event, panel_window


def test_named_defaults_are_fixed_across_source_types(service):
    settings = replace(service.settings, instructions='群默认', private_instructions='私默认', general_instructions='通用默认')
    for user in ('wxid_test', 'g@chatroom', 'ilink:peer', 'wecom:peer', 'daily-briefing'):
        assert settings.effective_for(user, '<DP> + <DPG> + <GPT>') == '私默认 + 群默认 + 通用默认'
    assert settings.effective_for('g@chatroom', '') == '群默认'
    assert settings.effective_for('wxid_test', '') == '私默认'
    assert settings.effective_for('g@chatroom', '<DF>') == '<DF>'
    nested = replace(settings, private_instructions='原样 <DPG>')
    assert nested.effective_for('g@chatroom', '<DP>') == '原样 <DPG>'


def test_shared_protocol_survives_role_overrides(service):
    settings = replace(service.settings, instructions='群角色', private_instructions='私聊角色', general_instructions='通用角色')
    cases = [('g@chatroom', '', '群角色'), ('ilink:peer', '', '私聊角色'),
             ('daily-briefing', '<DPG> 额外要求', '群角色 额外要求'),
             ('wecom:peer', '<GPT>', '通用角色'), ('ilink:peer', '独立角色', '独立角色')]
    for conversation, override, role in cases:
        prompt = settings.prompt_for(conversation, override)
        assert prompt == role + '\n\n' + BRIDGE_PROTOCOL
        assert prompt.count('[[CC:真实姓名]]') == 1
        assert prompt.count('[[FILE:完整绝对路径]]') == 1
    assert replace(settings, private_instructions='').prompt_for('ilink:peer') == BRIDGE_PROTOCOL


async def test_configured_group_additions_reach_model_and_can_be_empty(service):
    service.settings = replace(service.settings, instructions='群默认', private_instructions='私默认',
        added_prompts=AddedPrompts(group_background='自定义背景', group_explicit='<DPG> 明确'))
    await service.handle(group_event(service, '业务消息'))
    await service.handle(group_event(service, '/ai 当前请求'))
    request = service.adapter.calls[-1][1]
    assert request.prompt.startswith('自定义背景')
    assert '业务消息' in request.prompt and '当前请求' in request.prompt
    assert request.transport_instructions == '\n群默认 明确'
    service.settings = replace(service.settings, added_prompts=AddedPrompts(group_explicit=''))
    await service.handle(group_event(service, '/ai 再问'))
    assert service.adapter.calls[-1][1].transport_instructions == ''


async def test_configured_daily_additions_preserve_range_data(daily):
    briefing, history, adapter = daily
    briefing.settings = replace(briefing.settings, instructions='群默认', private_instructions='私默认',
        added_prompts=AddedPrompts(daily_request='自定义简报 <DPG>', daily_chat='<DP> 问答'))
    await briefing.generate()
    request = adapter.calls[-1][1]
    assert request.prompt.startswith('自定义简报 群默认')
    range_file = Path(briefing.state['report']).parent / 'range.json'
    assert str(range_file) in request.prompt and not range_file.exists()
    assert request.transport_instructions == ''
    await briefing.respond('question', {'sender':'operator','content':'查询项目'})
    assert adapter.calls[-1][1].transport_instructions == '私默认 问答'


def test_added_prompts_panel_roundtrip_and_empty_value(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        for name, editor in panel.added_editors.items():
            editor.setPlainText('' if name == 'attachments' else '<DPG> ' + name)
        panel.general_instructions.setPlainText('通用助手正文')
        raw = panel.form_data()
        settings = panel.control.validate(raw)
        assert settings.general_instructions == '通用助手正文'
        assert settings.effective_for('ilink:peer', '<GPT>') == '通用助手正文'
        assert settings.added_prompts.attachments == ''
        assert settings.added_prompts.daily_chat == '<DPG> daily_chat'
        panel.populate(raw)
        assert panel.form_data() == raw
        assert set(panel.added_editors) == set(ADDED_PROMPT_LABELS)
        assert 'cc_background' not in panel.added_editors
        assert 'group_idle' not in panel.added_editors


def test_obsolete_cc_background_is_ignored(config):
    path, raw = config
    raw['added_prompts'] = {'cc_background': '旧背景说明', 'personal_background': '个人资料说明'}
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    settings = load(path)
    assert not hasattr(settings.added_prompts, 'cc_background')
    assert settings.added_prompts.personal_background == '个人资料说明'
    assert '旧背景说明' not in settings.prompt_for('ilink:peer')


@pytest.mark.parametrize('value', [{'unknown': 'text'}, {'attachments': None}, 'bad'])
def test_invalid_added_prompts_rejected(config, value):
    path, raw = config
    raw['added_prompts'] = value
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    with pytest.raises(ValueError): load(path)


def test_general_prompt_in_additions_and_validation(config):
    path, raw = config
    raw['general_instructions'] = '通用正文'
    raw['added_prompts'] = {'attachments': '<GPT>'}
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    settings = load(path)
    assert settings.added('attachments', 'g@chatroom') == '通用正文'
    raw['general_instructions'] = None
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    with pytest.raises(ValueError, match='general_instructions'): load(path)
