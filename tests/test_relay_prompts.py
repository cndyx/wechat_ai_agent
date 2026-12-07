from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml
from PySide6.QtWidgets import QApplication

from agent_bridge.relay.settings import AddedPrompts, load
from agent_bridge.relay.panel import RelayPanel
from tests.test_relay import config, service
from tests.test_relay_context import group_event
from tests.test_relay_daily import daily


def test_named_defaults_are_fixed_across_source_types(service):
    settings = replace(service.settings, instructions='群默认', private_instructions='私默认', general_instructions='通用默认')
    for user in ('wxid_test', 'g@chatroom', 'ilink:peer', 'wecom:peer', 'daily-briefing'):
        assert settings.effective_for(user, '<DP> + <DPG> + <GPT>') == '私默认 + 群默认 + 通用默认'
    assert settings.effective_for('g@chatroom', '') == '群默认'
    assert settings.effective_for('wxid_test', '') == '私默认'
    assert settings.effective_for('g@chatroom', '<DF>') == '<DF>'
    nested = replace(settings, private_instructions='原样 <DPG>')
    assert nested.effective_for('g@chatroom', '<DP>') == '原样 <DPG>'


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
        added_prompts=AddedPrompts(daily_request='自定义简报 <DPG>', daily_format='格式规则', daily_chat='<DP> 问答'))
    await briefing.generate()
    request = adapter.calls[-1][1]
    assert request.prompt.startswith('自定义简报 群默认')
    assert briefing.state['range_file'] in request.prompt
    assert request.transport_instructions == '格式规则'
    await briefing.respond('question', {'sender':'operator','content':'查询项目'})
    assert adapter.calls[-1][1].transport_instructions == '私默认 问答'


def test_added_prompts_panel_roundtrip_and_empty_value(config, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    panel = RelayPanel(config[0])
    try:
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
        assert len(panel.added_editors) == 10
        assert 'group_idle' not in panel.added_editors
    finally:
        panel.quitting = True; panel.dirty = False; panel.close()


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
