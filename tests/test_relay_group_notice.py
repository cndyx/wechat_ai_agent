"""New WeChat groups can be enabled by quoting a notice in the selected chat."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from agent_bridge.relay.ilink import ILinkClient
from agent_bridge.relay.management import discover, quote_target
from agent_bridge.relay.settings import Source
from tests.helpers import CREDS, frame

GROUP = '123@chatroom'
ILINK = 'ilink:first:peer'


async def notify(service, recipient, source_ref='群号【<source.id>】'):
    prompts = replace(service.settings.added_prompts, source_ref=source_ref,
                      ilink_quoted_request='<message.quote>\n<message.text>')
    service.settings = replace(service.settings, discover_groups=True, group_notice_to=recipient, added_prompts=prompts)
    service.listener = Mock()
    db = SimpleNamespace(get_groups=lambda: [dict(username=GROUP, name='新群')])
    with patch('agent_bridge.relay.management.asyncio.sleep', side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await discover(service, db)
    assert GROUP not in service.sources


async def test_bare_source_id_matches_only_one_complete_group_in_notice(service):
    await notify(service, 'wecom:operator', '<source.id>')
    [(_, notice)] = service.bot.calls
    assert quote_target(service, notice) == GROUP
    assert quote_target(service, notice.replace(GROUP, '9' + GROUP)) is None
    assert quote_target(service, notice.replace(GROUP, GROUP + '2')) is None
    assert quote_target(service, notice + '\n456@chatroom') is None


@pytest.mark.parametrize('sender,known', [('operator', True), ('other', True), ('operator', False)])
async def test_wecom_private_enable(service, sender, known):
    await notify(service, 'wecom:operator')
    [(to, text)] = service.bot.calls
    assert to == 'operator' and '/enable' in text
    if not known:
        text = text.replace(GROUP, '999@chatroom')
    service.ingest_wecom(frame(chattype='single', text={'content': '/enable'}, quote={'text': {'content': text}},
                               **{'from': {'userid': sender}}))
    await service.handle(service.pending.get_nowait())
    assert service.bot.calls[1][0] == sender and not service.adapter.calls
    if known and sender == 'operator':
        service.listener.add_listener.assert_called_once_with(GROUP, service.ingest)
        assert service.sources[GROUP].label == '新群'
    else:
        service.listener.add_listener.assert_not_called()
        assert GROUP not in service.sources


@pytest.mark.parametrize('recipient,reference', [(ILINK, '1'), ('ilink:other:peer', '1'), (ILINK, '2')])
async def test_ilink_private_enable_requires_verified_quote(service, tmp_path, recipient, reference):
    service.sources[ILINK] = Source(ILINK, '测试 iLink', ilink_account='first')
    client = ILinkClient(tmp_path, CREDS, Mock(), 'first')
    service.ilinks['first'] = client
    client.post = AsyncMock(return_value={'message_id': 1})
    await notify(service, ILINK)
    sent = client.post.await_args.args[1]['msg']
    text = sent['item_list'][0]['text_item']['text']
    assert sent['to_user_id'] == 'peer' and '/enable' in text

    service.settings = replace(service.settings, group_notice_to=recipient)
    client.settings = service.settings
    ref = dict(svr_id=reference, message_item={'text_item': {'text': text}})
    msg = dict(from_user_id='peer', context_token='token',
               item_list=[dict(type=1, text_item={'text': '/enable'}, ref_msg=ref)])
    data = await client.message_data(msg, 'event')
    service.enqueue(('event', ILINK, data))
    await service.handle(service.pending.get_nowait())
    assert client.post.await_count == 2 and not service.bot.calls and not service.adapter.calls
    reply = client.post.await_args.args[1]['msg']
    assert reply['to_user_id'] == 'peer' and reply['context_token'] == 'token'
    assert (GROUP in service.sources) == (reference == '1' and recipient == ILINK)
    msg['item_list'][0]['text_item']['text'] = '请总结'
    normal = await client.message_data(msg, 'normal')
    assert GROUP in normal['content'] and normal['content'].endswith('请总结')


@pytest.mark.parametrize('chatid', ['test-group', 'other-group'])
async def test_only_notified_group_can_enable_personal_chat(service, chatid):
    await notify(service, 'wecom:group:test-group')
    [(to, text)] = service.bot.calls
    assert to == 'test-group'
    service.ingest_wecom(frame(chatid=chatid, text={'content': '@机器人 /enable'}, quote={'text': {'content': text}}))
    event = service.pending.get_nowait()
    assert event[1] == 'wecom:group:' + chatid
    await service.handle(event)
    assert (GROUP in service.sources) == (chatid == to)
    assert service.bot.calls[1][0] == chatid and not service.adapter.calls
