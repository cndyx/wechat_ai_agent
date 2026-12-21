from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from agent_bridge.relay.messages import MESSAGE_LABELS
from agent_bridge.relay.settings import ADDED_PROMPT_LABELS, BRIDGE_PROTOCOL, AddedPrompts, load
from tests.helpers import group_event, panel_window


def test_named_defaults_are_fixed_across_source_types(service):
    settings = replace(service.settings, instructions='群默认', private_instructions='私默认', general_instructions='通用默认')
    for user in ('wxid_test', 'g@chatroom', 'ilink:peer', 'wecom:peer', 'daily-briefing'):
        assert settings.effective_for(user, '<role.private> + <role.group> + <role.general>') == '私默认 + 群默认 + 通用默认'
    assert settings.effective_for('g@chatroom', '') == '群默认'
    assert settings.effective_for('wxid_test', '') == '私默认'
    assert settings.effective_for('g@chatroom', '<DF>') == '<DF>'
    nested = replace(settings, private_instructions='原样 <role.group>')
    assert nested.effective_for('g@chatroom', '<role.private>') == '原样 <role.group>'


def test_shared_protocol_survives_role_overrides(service):
    settings = replace(service.settings, instructions='群角色', private_instructions='私聊角色', general_instructions='通用角色')
    cases = [('g@chatroom', '', '群角色'), ('ilink:peer', '', '私聊角色'),
             ('daily-briefing', '<role.group> 额外要求', '群角色 额外要求'),
             ('wecom:peer', '<role.general>', '通用角色'), ('ilink:peer', '独立角色', '独立角色')]
    for conversation, override, role in cases:
        prompt = settings.prompt_for(conversation, override)
        assert prompt == BRIDGE_PROTOCOL + '\n' + role
        assert prompt.count('[[CC:真实姓名]]') == 1
        assert prompt.count('[[FILE:完整绝对路径]]') == 1
    assert replace(settings, private_instructions='').prompt_for('ilink:peer') == BRIDGE_PROTOCOL


def test_base_combines_effective_role_without_reexpanding_values(service):
    settings = replace(service.settings, private_instructions='私聊', general_instructions='通用',
                       added_prompts=AddedPrompts(protocol='协议', base_instructions=
                           '<role.effective>\n<session.info>\n<bridge.protocol>'))
    assert settings.prompt_for('ilink:peer', '<role.general> 追加', session_info='姓名 <role.private>') == (
        '通用 追加\n姓名 <role.private>\n协议')
    assert settings.prompt_for('g@chatroom', '独立角色') == '独立角色\n协议'
    assert settings.prompt_for('daily-briefing', '简报') == '简报\n协议'


async def test_configured_group_additions_reach_model_and_can_be_empty(service):
    service.settings = replace(service.settings, instructions='群默认', private_instructions='私默认',
        added_prompts=AddedPrompts(group_background='自定义背景\n<group.records>\n<message.text>', group_explicit='<role.group> 明确'))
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
        added_prompts=AddedPrompts(daily_request='自定义简报 <role.group>\n<briefing.range_file>'))
    await briefing.generate()
    request = adapter.calls[-1][1]
    assert request.prompt.startswith('自定义简报 群默认')
    range_file = Path(briefing.state['report']).parent / 'range.json'
    assert str(range_file) in request.prompt and not range_file.exists()
    assert request.transport_instructions == ''


def test_added_prompts_panel_roundtrip_and_empty_value(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        for name, editor in panel.added_editors.items():
            if name in MESSAGE_LABELS:
                if name == 'cc_message':
                    editor.setPlainText('转自 <source.name>｜<session.id>\n<message.text>')
                continue
            editor.setPlainText('' if name == 'group_explicit' else '<role.group> ' + getattr(AddedPrompts, name))
        panel.general_instructions.setPlainText('通用助手正文')
        raw = panel.form_data()
        settings = panel.control.validate(raw)
        assert settings.general_instructions == '通用助手正文'
        assert settings.effective_for('ilink:peer', '<role.general>') == '通用助手正文'
        assert settings.added_prompts.group_explicit == ''
        assert settings.added_prompts.cc_message == '转自 <source.name>｜<session.id>\n<message.text>'
        assert settings.added_prompts.daily_request == '<role.group> ' + AddedPrompts.daily_request
        panel.populate(raw)
        assert panel.form_data() == raw
        assert set(panel.added_editors) == set(ADDED_PROMPT_LABELS)
        assert not {'daily_chat', 'daily_context', 'daily_reply', 'daily_progress'} & panel.added_editors.keys()
        assert 'cc_background' not in panel.added_editors
        assert 'group_idle' not in panel.added_editors


def test_obsolete_cc_background_is_ignored(config):
    path, raw = config
    raw['added_prompts'] = {'cc_background': '旧背景说明', 'personal_background': '个人资料说明 <source.materials>'}
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    settings = load(path)
    assert not hasattr(settings.added_prompts, 'cc_background')
    assert settings.added_prompts.personal_background == '个人资料说明 <source.materials>'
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
    raw['added_prompts'] = {'attachments': '<role.general> <file.path>'}
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    settings = load(path)
    assert settings.added('attachments', 'g@chatroom', file=dict(path='a.pdf')) == '通用正文 a.pdf'
    raw['general_instructions'] = None
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    with pytest.raises(ValueError, match='general_instructions'): load(path)


def test_prompt_values_are_not_recursive_or_interpreted_as_backreferences(service):
    settings = replace(service.settings, private_instructions='<file.path>',
                       added_prompts=AddedPrompts(attachments='<role.private>|<file.display_name>|<file.path>'))
    assert settings.added('attachments', file=dict(display_name='<file.path><role.general>', path=r'C:\1\装箱单.pdf')) == (
        r'<file.path>|<file.path><role.general>|C:\1\装箱单.pdf')
    assert settings.added('personal_background', source=dict(materials='一\n二')) == '📎 用户预先发送的资料: {\n    一\n    二\n}'


@pytest.mark.parametrize('value,problem', [
    ('<file.display_name>', '缺少 <file.path>'),
    ('<file.unknown> <file.path>', '不支持 <file.unknown>'),
    ('<message.text> <file.path>', '不支持 <message.text>'),
    ('<file.display_name | <file.path>', '占位符应写成 <对象.属性>'),
    ('<file.path.name> <file.path>', '占位符应写成 <对象.属性>'),
    ('<file_path> <file.path>', '占位符应写成 <对象.属性>'),
])
def test_template_errors_identify_setting_and_field(config, value, problem):
    path, raw = config
    raw['added_prompts'] = {'attachments': value}
    path.write_text(yaml.safe_dump(raw), encoding='utf8')
    with pytest.raises(ValueError, match='附件说明') as exc:
        load(path, validate_credentials=False)
    assert problem in str(exc.value)


def test_sender_fields_and_context_role(service):
    settings = replace(service.settings, instructions='群角色', private_instructions='私聊角色',
        added_prompts=AddedPrompts(sender='<role.default> <sender.name> / <sender.id> / <message.text>'))
    identity = {'姓名': '张三', '渠道标识': 'u1'}
    assert settings.with_sender('g@chatroom', identity, '<message.quote>') == '群角色 张三 / u1 / <message.quote>'
    assert settings.effective_for('ilink:first:user', '<role.default>') == '私聊角色'


def test_all_prompt_fields_match_examples_and_grammar():
    from agent_bridge.relay.panel_prompts import EXAMPLES
    from agent_bridge.relay.settings import TOKEN, prompt_fields, prompt_error, render_template
    for name in ADDED_PROMPT_LABELS:
        assert not prompt_error(name, getattr(AddedPrompts, name))
        template = '\n'.join(f'<{key}>' for key in prompt_fields(name))
        assert not prompt_error(name, '/bind ' + template if name == 'bind_command' else template)
        assert not TOKEN.search(render_template(template, **EXAMPLES))
