"""Message templates exercised at the actual delivery boundary with offline senders."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge.models import Attachment
from agent_bridge.relay.settings import AddedPrompts, Source, prompt_error


def configure(service, **changes):
    service.settings = replace(service.settings, private_instructions='内部角色',
                               added_prompts=AddedPrompts(**changes))
    source = Source('ilink:second:peer', '李四 iLink', ilink_account='second')
    service.sources[source.conversation] = source
    service.ilinks['second'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    return service.ilinks['second'].send


async def test_copy_custom_frame_on_every_utf8_chunk(service):
    send = configure(service, cc_message='📩 <source.name> → <recipient.name>\n  <message.text>\n【<session.id>】')
    service.sessions.bind('wxid_test', 'ses_123')
    text = '到货🚚\n<session.id> <role.private> ' * 120
    await service.send_model_reply('[[CC:李四]]' + text + '[[/CC]]', '', 'a', 'wxid_test', {}, session_id='ses_123')
    prefix, suffix = '📩 测试来源 → 李四\n  ', '\n【ses_123】'
    sent = [call.args[1] for call in send.await_args_list]
    assert len(sent) > 1
    assert all(s.startswith(prefix) and s.endswith(suffix) and len(s.encode()) <= 1800 for s in sent)
    assert all(c.kwargs == {'cc_session_id': 'ses_123'} for c in send.await_args_list)
    assert ''.join(s[len(prefix):-len(suffix)] for s in sent) == text.strip()


async def test_private_reply_and_progress_do_not_decorate_commands(service):
    send = configure(service, ilink_reply='答复「<message.text>」', ilink_progress='⏱<message.text>…')
    user = 'ilink:second:peer'
    data = dict(origin='ilink')
    await service.send_model_reply('你好 <role.private>', '', 'a', user, data, session_id='test-thread')
    await service.send_reply('⏱处理', '', 'b', user, data, progress=True)
    await service.send_reply('/bind ' + user, '', 'c', user, data)
    assert [call.args[1] for call in send.await_args_list] == ['答复「你好 <role.private>」', '⏱处理…', '/bind ' + user]
    assert '<role.private>' in service.settings.message('command_help')
    assert '内部角色' not in service.settings.message('command_help')


async def test_wecom_changed_reply_frame(service):
    configure(service, wecom_reply='📦 [<task.id>]（<source.name>）\n<message.text>。')
    source = Source('wxid_test', '测试 来源')
    uid = '123456abcdef'
    await service.deliver('请查收\n两件', service.reply_frame(uid, source), uid, target='wecom:employee')
    assert service.bot.calls[-1][1] == '📦 [123456abcdef]（测试 来源）\n请查收\n两件。'


def test_message_composition_does_not_reinterpret_values(service):
    configure(service, base_instructions='<session.info>\n<bridge.protocol>|<role.effective>', protocol='协议',
              request_with_files='<message.text>\n附件 <message.attachments>')
    assert service.settings.prompt_for('ilink:second:peer') == '协议|内部角色'
    text = service.with_attachments('ilink:second:peer', '<message.attachments>', [Attachment('file', '清单', '1.pdf')])
    assert text == '<message.attachments>\n附件 [清单|1.pdf]'


@pytest.mark.parametrize('key,value', [
    ('cc_message', '<role.private> <session.id> <message.text>'),
    ('cc_message', '<message.text>'),
    ('daily_report', '<task.id> <message.text>'),
    ('daily_report', '<session.id>'),
    ('daily_footer', '<message.text>'),
    ('cc_message', '<session.id> <message.text> <message.text>'),
    ('wecom_reply', '<source.name> <message.text>'),
    ('bind_command', '转发给我 <source.id>'),
])
def test_unusable_message_formats_are_rejected(key, value):
    assert prompt_error(key, value)


def test_wechat_bot_qr_is_a_separate_bind_attachment_only():
    assert prompt_error('usage_ilink', '<wechat_bot.qr>')
    assert prompt_error('bind_guide', '名片<wechat_bot.qr>')
    assert not prompt_error('bind_guide', '发给<wechat_bot.name>\n<wechat_bot.qr>')


def test_daily_copy_template_and_optional_plain_footer():
    assert not prompt_error('daily_report', '<session.id>\n<message.text>')
    assert not prompt_error('daily_report', '<task.id><source.name><recipient.name><session.id><message.text>')
    assert not prompt_error('daily_footer', '')
    assert AddedPrompts.daily_footer == '以上为每日简报，无需回复。'


@pytest.mark.parametrize('template', ['wecom_reply', 'wecom_progress'])
def test_emoji_headers_keep_task_on_every_part(service, template):
    task = 'abc123def456'
    header = service.settings.message_frame(template, task=dict(id=task), source=dict(name='装配群'))
    parts = list(service.framed_parts('到货📎' * 500, header))
    assert len(parts) > 1
    for part in parts:
        assert len(part.encode('utf-8')) <= 1800
        assert '━━━━━━━━━━' in part
        assert task in part
        assert '装配群' in part
