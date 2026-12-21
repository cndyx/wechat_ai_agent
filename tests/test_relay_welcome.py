import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from agent_bridge.models import ProviderRun
from agent_bridge.relay import ilink
from agent_bridge.relay.history import MessageHistory
from agent_bridge.relay.management import private_help
from agent_bridge.relay.settings import BRIDGE_PROTOCOL, WELCOME_PROMPT, AddedPrompts, Source, check_source_update, load
from tests.helpers import CREDS, frame, message, personal_event


def test_greeting_prompt_is_short_and_separate_from_delivery_instructions():
    assert len(WELCOME_PROMPT) <= 35 and '我是DX助理' in WELCOME_PROMPT
    assert all(word not in WELCOME_PROMPT for word in ('发送', '抄送', '附件', '使用说明', '工具', '[[CC:', '[[FILE:'))
    assert len(BRIDGE_PROTOCOL) <= 170


def test_shared_prompts_load_from_config_and_require_restart(config):
    path, raw = config
    original = load(path)
    raw['added_prompts'] = {'protocol': '公共 <role.group>', 'welcome': '问候 <role.private>'}
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    updated = load(path)
    with pytest.raises(ValueError, match='重启'):
        check_source_update(original, updated)
    for user in ('ilink:peer', 'wecom:peer', 'g@chatroom', 'daily-briefing'):
        assert updated.prompt_for(user, '独立角色') == '公共 ' + updated.instructions + '\n独立角色'
    assert updated.added('welcome') == '问候 ' + original.private_instructions
    empty = replace(updated, added_prompts=AddedPrompts(protocol=''))
    assert empty.prompt_for('ilink:peer') == original.private_instructions


@pytest.mark.parametrize("origin,bound", [("ilink", False), ("ilink", True), ("wecom_private", False)])
def test_private_help_matches_channel_and_fits_one_message(origin, bound):
    tip = private_help(origin, bound=bound)
    assert len(tip.encode("utf-8")) <= 1800
    assert "单独" not in tip
    assert [line.split()[0] for line in tip.splitlines() if line.startswith("/")] == [
        "/new", "/bind" if origin == "ilink" and not bound else "/clear", "/prompt", "/help"]
    assert "/prompt set 内容" in tip and "设置提示词" in tip
    if origin == "ilink":
        sections = [section.splitlines() for section in tip.split("\n\n")]
        assert [lines[0] for lines in sections] == [
            "📌【使用提示】", "📎【批量处理图片和文件】", "📥【想转发资料进来？】", "⚡【常用指令】"]
        assert all(lines[1] == "━━━━━━━━━━" and lines[2] for lines in sections)
        assert "##" not in tip and "**" not in tip
        assert sections[0][2:] == ["打字或发语音提问、下指令。"]
        assert sections[1][2:] == ["可连续发图或文件，发文字/语音指令后一起处理。"]
        assert "/status" not in tip and "插件" not in tip
        if bound:
            assert '转发给👤"已绑定的个人微信私聊"' in tip and "/bind" not in tip
            assert sections[2][-1] == "注：合并转发中的文件可能无法读取。"
        else:
            assert sections[2][2] == "发送 /bind，添加👤DX助理的微信小号到联系人。"
            assert sections[2][-1] == '绑定后，把资料转发给👤"已接入的个人微信私聊"，回这里提问。'
    else:
        assert tip.startswith("**📌使用提示**\n") and "/bind" not in tip
        assert "**📎批量处理图片和文件**" in tip and "**⚡常用指令**" in tip
    assert "「。」" not in tip and "合并发送模式" not in tip and "20 秒" not in tip
    assert "停顿 10 秒" not in tip and "发文字/语音指令后一起处理" in tip


@pytest.mark.parametrize("bound", [True, False])
def test_help_names_the_receiving_wechat_account(bound):
    nickname = "测试助理(只读)"
    tip = private_help("ilink", bound=bound, nickname=nickname)
    assert tip.count(f'👤"{nickname}"') == 1
    assert "那个私聊" not in tip and "已接入的个人微信私聊" not in tip
    assert len(tip.encode("utf-8")) <= 1800
    assert nickname not in private_help("wecom_private", nickname=nickname)


async def finish(service):
    await asyncio.wait_for(asyncio.gather(*service.running_tasks, *service.ilink_tasks), 2)


@pytest.fixture
def scanned(service, monkeypatch):
    def save(directory, value):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'login.dpapi').touch()

    monkeypatch.setattr(ilink, 'save_login', save)
    login = ilink.store_account(service.settings.state_dir / 'ilink', CREDS)
    account = login['account']
    user = ilink.conversation_id(account, login['peer'])
    client = SimpleNamespace(credentials=CREDS, receive=AsyncMock(), send=AsyncMock(return_value=('sent', None)),
                             typing_ticket=AsyncMock(return_value=''), send_file=AsyncMock())
    monkeypatch.setattr(ilink, 'ILinkClient', lambda *a, **kw: client)
    return Source(user, '新用户', ilink_account=account), client


async def test_configured_welcome_for_scan_and_new_keeps_help_first(service, scanned):
    source, client = scanned
    service.sources[source.conversation] = source
    service.settings = replace(service.settings, private_instructions='私聊角色',
                               added_prompts=AddedPrompts(welcome='问候 <role.private>'))
    service.adapter.archive_session = AsyncMock()
    await service.start_ilinks()
    await finish(service)
    service.enqueue(message(source.conversation, '/new', 'reset'))
    await finish(service)
    assert [request.prompt for _, request in service.adapter.calls] == ['问候 私聊角色'] * 2
    sent = [call.args[1] for call in client.send.await_args_list]
    assert sent[:2] == sent[-2:] == [private_help('ilink'), '回答']


async def test_blank_welcome_keeps_guide_without_model_for_scan_and_new(service, scanned):
    source, client = scanned
    user = source.conversation
    service.sources[user] = source
    service.settings = replace(service.settings, added_prompts=AddedPrompts(welcome=' \n '))
    await service.start_ilinks()
    await finish(service)
    client.send.assert_awaited_once_with('peer', private_help('ilink'), None)
    service.adapter.archive_session = AsyncMock()
    service.sessions.bind(user, 'old')
    service.enqueue(message(user, '/new', 'reset'))
    await finish(service)
    service.adapter.archive_session.assert_awaited_once_with('old')
    assert not service.sessions.get(user) and not service.ilink_welcomes
    assert not service.adapter.created and not service.adapter.calls
    _, confirm, tip = [call.args for call in client.send.await_args_list]
    assert '已重置' in confirm[1] and tip == ('peer', private_help('ilink'), 'reset')


async def test_empty_welcome_keeps_wecom_guide_and_first_user_turn(service):
    user = 'wecom:operator'
    service.sources[user] = Source(user, '用户')
    service.settings = replace(service.settings, added_prompts=AddedPrompts(welcome=''))
    route = dict(kind='文本', origin='wecom_private', reply_target='operator', sender=user)
    await service.handle(('reset', user, dict(route, content='/new')))
    assert not service.adapter.created and not service.adapter.calls
    confirm, tip = service.bot.calls
    assert '已重置' in confirm[1] and tip == ('operator', private_help('wecom_private'))
    await service.handle(('question', user, dict(route, content='你好')))
    assert [req.prompt for _, req in service.adapter.calls] == ['你好']


async def test_hot_added_qr_runs_one_turn_then_help_and_greeting_before_any_input(service, config, scanned):
    source, client = scanned
    user = source.conversation
    path, raw = config
    (service.settings.state_dir / 'wechat-contact-qr.jpg').write_bytes(b'contact-qr')
    raw['sources'].append(dict(conversation=user, label=source.label, ilink_account=source.ilink_account))
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    order = []

    async def run(native, request, **callbacks):
        order.append((request.prompt, request.input_attachments, callbacks))
        return ProviderRun((), SimpleNamespace(final_response='你好，今天想处理什么？'), native.native_session_id)

    async def send(peer, text, token):
        order.append((peer, text, token))
        return 'sent', None

    service.adapter.run = run
    client.send.side_effect = send
    await service.reload_sources(None)
    await finish(service)
    client.send_file.assert_not_awaited()
    assert '问候' in order[0][0] and '我是DX助理' in order[0][0] and order[0][1:] == ((), {})
    assert order[1:] == [('peer', private_help('ilink'), None), ('peer', '你好，今天想处理什么？', None)]
    assert service.sessions.get(user) == 'test-thread'
    assert not service.ilink_welcomes and not service.bot.calls
    assert not service.private_buffers and service.pending.empty()

    # Saving again, then restarting even with the conversation unbound, must not resend.
    await service.reload_sources(None)
    service.sessions.unbind(user)
    service.ilinks.clear()
    await service.start_ilinks()
    await finish(service)
    assert len(order) == 3


async def test_qr_preserves_first_question_background_and_reuses_the_new_session(service, scanned, tmp_path):
    source, client = scanned
    user = source.conversation
    service.sources[user] = source
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], reply_to=user)
    await service.handle(personal_event(service, content='待提交的资料'))
    service.history = MessageHistory(tmp_path / 'messages.jsonl', 'test-account')
    service.adapter.steer = AsyncMock(return_value=True)
    started, release = asyncio.Event(), asyncio.Event()
    original = service.adapter.run

    async def run(native, request, **kwargs):
        if not started.is_set():
            started.set()
            await release.wait()
        return await original(native, request, **kwargs)

    service.adapter.run = run
    await service.start_ilinks()
    await asyncio.wait_for(started.wait(), 1)
    assert not service.live_requests and not client.send.called
    incoming = message(user, '核对清单', 'first-question')
    incoming[2]['context_token'] = 'private-context'
    service.enqueue(incoming)
    question = service.dispatch(await service.next_event())
    await asyncio.sleep(0)
    assert not question.done() and not client.send.called
    release.set()
    await finish(service)
    service.adapter.steer.assert_not_awaited()
    assert service.adapter.created == [user]
    first, second = service.adapter.calls
    assert first[0].native_session_id == second[0].native_session_id == 'test-thread'
    assert '待提交的资料' not in first[1].prompt and '核对清单' not in first[1].prompt
    assert '待提交的资料' in second[1].prompt and '核对清单' in second[1].prompt
    assert not service.personal_context
    assert [c.args for c in client.send.await_args_list] == [
        ('peer', text, 'private-context') for text in [private_help('ilink', bound=True), '回答', '回答']]
    assert 'private-context' not in service.history.path.read_text(encoding='utf-8')


async def test_private_new_cancels_an_unfinished_qr_greeting(service, scanned):
    source, client = scanned
    user = source.conversation
    service.sources[user] = source
    started = asyncio.Event()
    original = service.adapter.run

    async def blocked(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    service.adapter.run = blocked
    service.adapter.archive_session = AsyncMock()
    await service.start_ilinks()
    await asyncio.wait_for(started.wait(), 1)
    first = service.active_task
    service.adapter.run = original
    service.enqueue(message(user, '/new', 'reset'))
    await asyncio.wait_for(service.reset_tasks[user], 1)
    await finish(service)
    assert first.cancelled() and not service.ilink_welcomes
    assert service.adapter.created == [user, user]
    confirm, help_text, greeting = [c.args for c in client.send.await_args_list]
    assert '已重置' in confirm[1]
    assert help_text == ('peer', private_help('ilink'), 'reset')
    assert greeting == ('peer', '回答', 'reset')


async def test_wecom_private_new_and_immediate_question_reach_sender_in_order(service):
    service.adapter.archive_session = AsyncMock()
    service.sessions.bind('wecom:operator', 'old')
    for i, text in enumerate(['/new', '请看订单。']):
        service.ingest_wecom(frame(chattype='single', chatid='', quote=None, msgid=str(i), text=dict(content=text)))
    service.dispatch(await service.next_event())
    await finish(service)
    service.adapter.archive_session.assert_awaited_once_with('old')
    assert service.adapter.created == ['wecom:operator']
    welcome, question = [request for _, request in service.adapter.calls]
    assert '问候' in welcome.prompt and '我是DX助理' in welcome.prompt
    assert question.prompt == '请看订单。'
    assert [target for target, _ in service.bot.calls] == ['operator'] * 4
    confirm, tip, greeting, reply = [text for _, text in service.bot.calls]
    assert '已重置' in confirm and tip == private_help('wecom_private') and '/bind' not in tip
    assert greeting == '回答' and reply.endswith('回答')


async def test_welcome_filters_external_deliveries(service, scanned):
    source, client = scanned
    service.sources[source.conversation] = source
    text = '你好！\n[[CC:张三]]抄送内容[[/CC]]\n[[FILE:C:/private.txt]]'
    service.adapter.run = AsyncMock(return_value=ProviderRun((), SimpleNamespace(final_response=text), 'test-thread'))
    await service.start_ilinks()
    await finish(service)
    assert [c.args[1] for c in client.send.await_args_list] == [private_help('ilink'), '你好！']
    client.send_file.assert_not_awaited()


async def test_unconfirmed_help_does_not_send_greeting_or_repeat_on_restart(service, scanned):
    source, client = scanned
    service.sources[source.conversation] = source
    client.send.return_value = ('unknown', 'unconfirmed')
    await service.start_ilinks()
    await finish(service)
    service.ilinks.clear()
    await service.start_ilinks()
    await finish(service)
    client.send.assert_awaited_once_with('peer', private_help('ilink'), None)
    assert len(service.adapter.calls) == 1


async def test_model_error_still_sends_help_and_does_not_replay_the_greeting(service, scanned):
    source, client = scanned
    user = source.conversation
    service.sources[user] = source
    service.adapter.error = ConnectionError('unavailable')
    service.adapter.archive_session = AsyncMock()
    await service.start_ilinks()
    await finish(service)
    client.send.assert_awaited_once_with('peer', private_help('ilink'), None)
    assert not service.sessions.get(user)
    service.adapter.error = None
    service.enqueue(message(user, '新问题', 'question'))
    await service.dispatch(await service.next_event())
    assert len(service.adapter.calls) == 2 and service.adapter.calls[-1][1].prompt == '新问题'
    assert [c.args[1] for c in client.send.await_args_list] == [private_help('ilink'), '回答']


async def test_private_reset_waits_for_archive_without_blocking_another_user(service):
    user, other = 'ilink:a', 'ilink:b'
    for target in [user, other]:
        service.sources[target] = Source(target, target)
    service.sessions.bind(user, 'retired')
    service.send_reply = AsyncMock(return_value='sent')
    started, release = asyncio.Event(), asyncio.Event()

    async def archive(thread):
        started.set()
        await release.wait()

    service.adapter.archive_session = archive
    service.enqueue(message(user, '/new', 'reset'))
    await asyncio.wait_for(started.wait(), 1)
    service.enqueue(message(user, '我有问题', 'latest'))
    service.dispatch(await service.next_event())
    try:
        await asyncio.wait_for(service.dispatch(message(other, '先回答我', 'other')), 1)
        assert service.adapter.created == [other]
        assert user in service.ilink_welcomes
    finally:
        release.set()
        await finish(service)
    assert service.adapter.created == [other, user]
    _, welcome, question = [req for _, req in service.adapter.calls]
    assert '问候' in welcome.prompt and '我是DX助理' in welcome.prompt
    assert question.prompt == '我有问题'
    assert not service.ilink_welcomes
    assert [c.args[4].get('context_token') for c in service.send_reply.await_args_list
            if c.args[3] == user] == ['reset', 'latest', 'latest', 'latest']


async def test_failed_private_reset_never_opens_a_welcome_thread(service, monkeypatch):
    user = 'ilink:a'
    service.sources[user] = Source(user, user)
    service.send_reply = AsyncMock(return_value='sent')

    def fail(_):
        raise OSError('write failed')

    monkeypatch.setattr(service.sessions, 'unbind', fail)
    service.enqueue(message(user, '/new', 'reset'))
    await finish(service)
    assert not service.adapter.created and not service.adapter.calls
    service.send_reply.assert_awaited_once()
    assert '重置未完成' in service.send_reply.await_args.args[0]


async def test_reset_before_scan_task_starts_only_greets_once(service, scanned):
    source, client = scanned
    user = source.conversation
    service.sources[user] = source
    await service.start_ilinks()
    service.enqueue(message(user, '/new', 'reset'))
    await asyncio.wait_for(service.reset_tasks[user], 1)
    await asyncio.sleep(0)
    await finish(service)
    assert not service.running_tasks and not service.ilink_welcomes
    assert len(service.adapter.calls) == 1
    assert [c.args[1] for c in client.send.await_args_list[1:]] == [private_help('ilink'), '回答']
