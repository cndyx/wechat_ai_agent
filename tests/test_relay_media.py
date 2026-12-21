import asyncio
import hashlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from agent_bridge.relay.media import MediaReader, forward_text, xml_root
from agent_bridge.relay.service import accept
from tests.helpers import group_event, raw


def card(kind, body=''):
    return f'<msg><appmsg><type>{kind}</type><title>测试</title>{body}</appmsg></msg>'


def test_forward_body_not_summary_and_nested():
    xml = card(19, '<des>错误摘要</des><recorditem><![CDATA[<recordinfo><datalist>'
        '<dataitem datatype="1"><sourcename>甲</sourcename><datadesc>实际正文</datadesc></dataitem>'
        '<dataitem datatype="17"><recordinfo><datalist><dataitem datatype="1">'
        '<datadesc>嵌套正文</datadesc></dataitem></datalist></recordinfo></dataitem>'
        '<dataitem datatype="2"/></datalist></recordinfo>]]></recorditem>')
    text = forward_text(xml_root(xml).find('appmsg'))
    assert '实际正文' in text and '嵌套正文' in text and '错误摘要' not in text
    assert '图片' in text and '正文未读取' in text
    assert '缺少记录正文' in forward_text(xml_root(card(19)).find('appmsg'))


@pytest.mark.parametrize('xml', ['<!DOCTYPE x><x/>', '<!ENTITY x "foo"><x/>'])
def test_reject_unsupported_xml(xml):
    with pytest.raises(ValueError):
        xml_root(xml)


@pytest.mark.parametrize('filename,marker', [
    ('local_thumb.png', '[缩略图]'), ('local.png', '[图片]'), ('local_h.png', '[原图]')])
def test_file_and_image_export_pass_exact_identity(tmp_path, filename, marker):
    calls = []
    def download(user, local_id, **kwargs):
        calls.append((user, local_id, kwargs['shard']))
        if kind == '图片':
            assert kwargs['tier'] == 'best'
            assert set(kwargs) == {'tier', 'save_dir', 'shard'}
        path = Path(kwargs['save_dir']) / filename
        Image.new('RGB', (2, 2)).save(path)
        return str(path)
    reader = MediaReader(None, tmp_path, SimpleNamespace(download_image=download, download_file=download))
    for kind, content, expected in [('图片', '', 'image'), ('文件/链接/卡片', card(6), 'file')]:
        text, attachments = reader.prepare(expected, 'group', dict(kind=kind, content=content, local_id=7, shard='shard2'))
        assert text == (marker if expected == 'image' else '[文件]')
        assert len(attachments) == 1 and attachments[0].kind == expected
        assert Path(attachments[0].path).is_file()
    assert calls == [('group', 7, 'shard2')] * 2


def test_missing_file_and_outside_path_not_attached(tmp_path):
    reader = MediaReader(None, tmp_path / 'cache', SimpleNamespace(download_file=lambda *a, **k: None))
    data = dict(kind='文件', content=card(6), local_id=1)
    text, attachments = reader.prepare('missing', 'group', data)
    assert '未下载' in text and not attachments
    outside = tmp_path / 'outside.txt'
    outside.write_text('outside')
    reader.downloader.download_file = lambda *a, **k: str(outside)
    text, attachments = reader.prepare('outside', 'group', data)
    assert '读取失败' in text and not attachments


def test_forward_full_text_is_preserved(tmp_path):
    reader = MediaReader(None, tmp_path, SimpleNamespace(download_forward_files=lambda *a, **k: {}))
    body = '正文' * 1000
    text, attachments = reader.prepare('record', 'group', dict(kind='文件/链接/卡片', local_id=9,
        content=card(19, f'<recorditem><![CDATA[<recordinfo><datalist><dataitem datatype="1">'
            f'<datadesc>{body}</datadesc></dataitem></datalist></recordinfo>]]></recorditem>')))
    assert len(text) < 1000
    assert body in Path(attachments[0].path).read_text(encoding='utf-8')


def test_forward_templates_preserve_data_and_only_attach_hint_to_preview(service, tmp_path):
    custom = replace(service.settings.added_prompts,
        forward_header='【<record.title>】', forward_line='<sender.name><message.time> / <message.text>',
        forward_item='<file.type>|<file.display_name>', media_unavailable='注意 <file.type><file.reason>',
        forward_summary='<record.hint>\n<record.excerpt>\n<record.notes>', forward_record='见附件')
    downloader = SimpleNamespace(download_forward_files=lambda *a, **k: {'missing': [1]})
    reader = MediaReader(None, tmp_path, downloader, settings=replace(service.settings, added_prompts=custom))
    content = card(19, '<recorditem><![CDATA[<recordinfo><datalist>'
        '<dataitem datatype="1"><sourcename>甲</sourcename><sourcetime>08:00</sourcetime>'
        '<datadesc>核对 &lt;role.private&gt; 和 &lt;record.hint&gt;</datadesc></dataitem>'
        '<dataitem datatype="8"><sourcename>乙</sourcename><datatitle>清单.pdf</datatitle></dataitem>'
        '</datalist></recordinfo>]]></recorditem>')
    text, files = reader.prepare('record', 'group', dict(kind='文件/链接/卡片', local_id=1, content=content))
    expected = '【测试】\n甲 08:00 / 核对 <role.private> 和 <record.hint>\n乙 / 文件|清单.pdf'
    assert text == f'见附件\n{expected}\n注意 部分记录内文件未下载或校验失败'
    assert Path(files[0].path).read_text(encoding='utf-8') == expected


def test_wechat_card_location_and_missing_media_templates(service, tmp_path):
    custom = replace(service.settings.added_prompts, wechat_field='<field.label>=<field.value>',
        wechat_location='定位 <location.fields>', wechat_card='<card.title>/<card.type> <card.fields>',
        wechat_file_missing='缺少 <file.display_name>', media_unavailable='<file.type>/<file.reason>')
    downloader = SimpleNamespace(download_file=lambda *a, **k: None, download_image=lambda *a, **k: None)
    reader = MediaReader(None, tmp_path, downloader, settings=replace(service.settings, added_prompts=custom))
    for kind, content, expected in [
        ('位置', '<msg><location poiname="园区" label="西门"/></msg>', '定位 名称=园区\n地址=西门'),
        ('文件/链接/卡片', card(5, '<des>合同</des>'), '测试/5 说明=合同'),
        ('位置', '<msg/>', '位置/缺少位置元数据'),
        ('文件/链接/卡片', '<msg/>', '文件/链接/卡片/缺少元数据'),
        ('文件', card(6), '缺少 测试'), ('图片', '', '图片/本地缓存不可用'), ('文件', '<msg>', '文件/读取失败')]:
        assert reader.prepare('event', 'user', dict(kind=kind, content=content, local_id=2)) == (expected, ())


async def test_group_media_reaches_next_request(service, tmp_path):
    group_event(service, 'prepare')
    def download(*args, **kwargs):
        path = Path(kwargs['save_dir']) / 'image.png'
        Image.new('RGB', (2, 2)).save(path)
        return path
    service.media = MediaReader(None, tmp_path, SimpleNamespace(download_image=download))
    event = accept(raw(username='test@chatroom', type='图片', content='sensitive raw xml'),
                   service.sources, service.self_id, service.settings.account)
    await service.handle(event)
    assert not service.adapter.calls
    await service.handle(group_event(service, '/ai 描述图片'))
    request = service.adapter.calls[0][1]
    assert len(request.input_attachments) == 1
    assert request.input_attachments[0].kind == 'image'
    assert 'sensitive raw xml' not in request.prompt
    assert request.input_attachments[0].path not in request.prompt
    assert '已作为图片附件提供' not in request.prompt


@pytest.mark.parametrize('encrypted,thumbnail', [(False, False), (True, False), (False, True)])
def test_forward_image_verified_and_attached(tmp_path, encrypted, thumbnail):
    cache = tmp_path / 'account' / 'cache'
    cache.mkdir(parents=True)
    image = cache / 'opaque.png'
    Image.new('RGB', (8, 6), 'red').save(image)
    data = image.read_bytes()
    digest = hashlib.md5(data).hexdigest()
    if encrypted:
        image.unlink()
        (cache / (digest + '.dat')).write_bytes(b'encrypted')
    downloader = SimpleNamespace(download_forward_files=lambda *a, **k: {}, decrypt_image=lambda path: data)
    reader = MediaReader(SimpleNamespace(account_dir=cache.parent), tmp_path / 'exports', downloader)
    tag, size = ('thumbfullmd5', 'thumbsize') if thumbnail else ('fullmd5', 'datasize')
    record = f'<recordinfo><datalist><dataitem datatype="17"><recordinfo><datalist><dataitem datatype="2">'
    record += f'<{tag}>{digest}</{tag}><{size}>{len(data)}</{size}>'
    record += '</dataitem></datalist></recordinfo></dataitem></datalist></recordinfo>'
    text, attachments = reader.prepare('record', 'group', dict(kind='文件/链接/卡片', local_id=23,
        content=card(19, f'<recorditem><![CDATA[{record}]]></recorditem>')))
    assert [a.kind for a in attachments] == ['file', 'image']
    assert 'forward-image-2.png' in text
    if thumbnail:
        assert '缩略图' in text
    with Image.open(attachments[1].path) as actual:
        assert actual.size == (8, 6)


def test_forward_wrong_digest_is_not_substituted(tmp_path):
    cache = tmp_path / 'account' / 'cache'
    cache.mkdir(parents=True)
    image = cache / 'opaque.png'
    Image.new('RGB', (8, 6)).save(image)
    reader = MediaReader(SimpleNamespace(account_dir=cache.parent), tmp_path / 'exports',
        SimpleNamespace(download_forward_files=lambda *a, **k: {}))
    record = '<recordinfo><datalist><dataitem datatype="2"><fullmd5>' + 'a' * 32
    record += f'</fullmd5><datasize>{image.stat().st_size}</datasize></dataitem></datalist></recordinfo>'
    text, attachments = reader.prepare('missing', 'group', dict(kind='文件/链接/卡片', local_id=23,
        content=card(19, f'<recorditem><![CDATA[{record}]]></recorditem>')))
    assert len(attachments) == 1 and attachments[0].kind == 'file'
    assert '校验未通过' in text


async def test_location_and_request_are_merged_into_model_input(service, tmp_path):
    from agent_bridge.relay.settings import Source
    service.sources['test@chatroom'] = Source('test@chatroom', '测试群', prefix='/ai')
    service.media = MediaReader(None, tmp_path)
    location = '<msg><location poiname="测试园区" label="测试路158号" x="30.22" y="120.32"/></msg>'
    for i, kind, content in [(1, '位置', location), (2, '文本', '/ai 这是办公室地址。')]:
        incoming = accept(raw(username='test@chatroom', local_id=i, type=kind, content=content),
                          service.sources, service.self_id, service.settings.account)
        assert incoming is not None
        service.enqueue(incoming)
        await service.handle(await service.next_event())
    assert len(service.adapter.calls) == 1
    prompt = service.adapter.calls[0][1].prompt
    for value in ['名称：测试园区', '地址：测试路158号', '纬度：30.22', '经度：120.32', '这是办公室地址。']:
        assert value in prompt
    assert '<location' not in prompt


def test_link_card_preserves_description_content_and_url(tmp_path):
    reader = MediaReader(None, tmp_path)
    text, attachments = reader.prepare('link', 'user', dict(kind='文件/链接/卡片',
        content=card(5, '<des>邀请加入测试群</des><content>卡片内容</content>'
                     '<url><![CDATA[https://example.test/invite?a=1&b=2]]></url>')))
    assert '说明：邀请加入测试群' in text and '内容：卡片内容' in text
    assert '链接：https://example.test/invite?a=1&b=2' in text
    assert '正文未解析' not in text and not attachments


@pytest.mark.parametrize('kind,content,expected', [
    ('位置', '<msg/>', '缺少位置元数据'),
    ('位置', '<msg><location/></msg>', '缺少位置元数据'),
    ('位置', '<msg>', '读取失败'),
    ('文件/链接/卡片', card(999), '卡片未提供说明、内容或链接'),
])
def test_card_missing_data_is_explicit(tmp_path, kind, content, expected):
    text, attachments = MediaReader(None, tmp_path).prepare('missing', 'user', dict(kind=kind, content=content))
    assert expected in text and not attachments


def test_forward_over_old_limits_keeps_all_text_and_nested_records():
    import xml.etree.ElementTree as ET
    app = ET.Element('appmsg')
    record = ET.Element('recordinfo')
    items = ET.SubElement(record, 'datalist')
    for i in range(105):
        item = ET.SubElement(items, 'dataitem', datatype='1')
        ET.SubElement(item, 'datadesc').text = f'{i}:' + '长' * 10001
    for _ in range(5):
        nested = ET.SubElement(items, 'dataitem', datatype='17')
        items = ET.SubElement(ET.SubElement(nested, 'recordinfo'), 'datalist')
    item = ET.SubElement(items, 'dataitem', datatype='1')
    ET.SubElement(item, 'datadesc').text = '最深正文'
    ET.SubElement(app, 'recorditem').text = ET.tostring(record, encoding='unicode')
    text = forward_text(app)
    assert '104:' + '长' * 10001 in text and '最深正文' in text
    assert '截断' not in text and '后续未展开' not in text


def test_large_valid_xml_is_not_rejected_by_arbitrary_size():
    assert len(xml_root('<x>' + 'a' * 2_000_001 + '</x>').text) == 2_000_001


def test_type74_uses_native_result_first(tmp_path):
    def download(user, local_id, *, save_dir, shard):
        assert (user, local_id, shard) == ('room', 9, 'shard2')
        path = Path(save_dir) / 'ok.txt'
        path.write_bytes(b'from SDK')
        return str(path)

    reader = MediaReader(None, tmp_path, SimpleNamespace(download_file=download))
    text, files = reader.prepare('native', 'room', dict(
        kind='文件', content=card(74), local_id=9, shard='shard2'))
    assert text == '[文件]'
    assert Path(files[0].path).read_bytes() == b'from SDK'


@pytest.fixture
def media_sdk(monkeypatch):
    import io
    import sys

    # The dependency wraps stdout on import. Keep pytest's capture stream open.
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', io.StringIO())
        import wechatauto
    return wechatauto


@pytest.fixture
def wechat_files(service, tmp_path, media_sdk):
    from wechatauto.db import Listener
    rows = {}
    cache = tmp_path / 'wechat' / 'msg' / 'file' / '2026-12'
    cache.mkdir(parents=True)
    db = SimpleNamespace(account_dir=str(tmp_path / 'wechat'),
        get_message_rows_for_media=lambda user, local_id: [
            row for (who, num, _), row in rows.items() if (who, num) == (user, local_id)],
        get_message_row=lambda user, local_id, *, shard, **kwargs: rows[(user, local_id, shard)])
    service.media = MediaReader(db, tmp_path / 'attachments')
    listener = Listener(db, watermark_file='')
    service.media.start_files(listener)
    auto = service.media.files
    assert auto.listener is listener
    assert type(service.media.downloader) is media_sdk.MediaDownloader
    group_event(service, 'prepare')

    def put(kind, name, payload, *, user='test@chatroom', num=11, shard='shard2', saved=None):
        digest = hashlib.md5(payload).hexdigest()
        xml = (f'<msg><appmsg><type>{kind}</type><title>{name}</title>'
               f'<appattach><totallen>{len(payload)}</totallen></appattach>'
               f'<md5>{digest}</md5></appmsg></msg>')
        rows[user, num, shard] = dict(local_type=(kind << 32) | 49, content=xml, server_id=123, shard=shard)
        if saved is not None:
            (cache / name).write_bytes(saved)
        return accept(raw(username=user, type='文件/链接/卡片', content=xml, local_id=num, shard=shard),
                      service.sources, service.self_id, service.settings.account)
    try:
        yield put
    finally:
        auto.stop()


@pytest.mark.parametrize('kind', [6, 74])
async def test_file_cards_use_sdk_and_reach_group_model(service, wechat_files, kind):
    data = b'archive'
    incoming = wechat_files(kind, '气割.zip', data, saved=data if kind == 6 else None)
    await service.handle(incoming)
    auto = service.media.files
    if kind == 74:
        assert len(auto.status()['pending']) == 1
        # Same local_id and sort_seq. The SDK must re-read the row without a new message.
        updated = wechat_files(6, '气割.zip.1', data, saved=data)
        assert incoming[0] == updated[0]
    await asyncio.wait_for(service.handle(group_event(service, '/ai 读取附件')), 5)
    request = service.adapter.calls[-1][1]
    attachment, = request.input_attachments
    assert attachment.name == '气割.zip'
    assert Path(attachment.path).read_bytes() == data
    assert request.prompt.count(f'[气割.zip|{attachment.path}]') == 1
    assert '等待微信下载' not in request.prompt and '_file_result' not in request.prompt
    assert not auto.status()['pending'] and not service.media.pending_files


async def test_one_listener_tracks_multiple_files_out_of_order(service, wechat_files):
    source = service.sources['wxid_test']
    service.sources['wxid_test'] = replace(source, reply_to='ilink:peer')
    first = dict(user='wxid_test', shard='one')
    second = dict(user='wxid_test', shard='two')
    for name, who in [('A', first), ('B', second), ('C', dict(shard='one'))]:
        await service.handle(wechat_files(74, name, name.encode(), **who))
    files = service.media.files
    assert len(files.status()['pending']) == 3
    wechat_files(6, 'B', b'B', saved=b'B', **second)
    wechat_files(6, 'C', b'C', saved=b'C', shard='one')
    await asyncio.to_thread(files._retry_pending_once)
    assert list(service.media.pending_files) == [('wxid_test', 11, 'one')]
    await service.handle(group_event(service, '/ai 核对'))
    group, = service.adapter.calls[-1][1].input_attachments
    assert group.name == 'C' and Path(group.path).read_bytes() == b'C'
    wechat_files(6, 'A', b'A', saved=b'A', **first)
    await asyncio.to_thread(files._retry_pending_once)
    prompt, attachments = await service.personal_background('test', 'ilink:peer', '核对', ())
    assert [(a.name, Path(a.path).read_bytes()) for a in attachments] == [('A', b'A'), ('B', b'B')]
    assert '等待微信下载' not in prompt
    assert not service.media.pending_files and not files.status()['pending']


async def test_waiting_for_file_releases_worker_and_ignores_wrong_digest(service, wechat_files):
    await service.run_event(wechat_files(74, 'a.txt', b'right', saved=b'wrong'))
    task = service.dispatch(group_event(service, '/ai 读取附件'))
    await asyncio.sleep(0)
    assert not task.done()
    await asyncio.wait_for(service.run_event(group_event(service, '/ai 其他', 'other@chatroom')), 2)
    assert not task.done() and not service.adapter.calls[-1][1].input_attachments
    wechat_files(6, 'a.txt', b'right', saved=b'wrong')
    await asyncio.to_thread(service.media.files._retry_pending_once)
    assert not task.done() and len(service.media.pending_files) == 1
    wechat_files(6, 'a.txt', b'right', saved=b'right')
    await asyncio.wait_for(task, 5)
    attachment, = service.adapter.calls[-1][1].input_attachments
    assert Path(attachment.path).read_bytes() == b'right'
    assert not service.processing_lock.locked()


async def test_cleared_personal_file_stays_cleared(service, wechat_files):
    await service.handle(wechat_files(74, 'file.txt', b'data', user='wxid_test'))
    service.clear_waiting('wxid_test')
    wechat_files(6, 'file.txt', b'data', saved=b'data', user='wxid_test')
    await asyncio.to_thread(service.media.files._retry_pending_once)
    assert not service.media.pending_files and not service.personal_context and not service.adapter.calls


async def test_expired_download_reports_unread_and_releases_worker(service, wechat_files):
    service.media.files.pending_timeout = 0
    await service.run_event(wechat_files(74, '未完成.txt', b'data'))
    await asyncio.to_thread(service.media.files._retry_pending_once)
    await asyncio.wait_for(service.run_event(group_event(service, '/ai 核对')), 3)
    request = service.adapter.calls[-1][1]
    assert '未完成.txt' in request.prompt and '正文未读取' in request.prompt
    assert not request.input_attachments and not service.media.pending_files
    assert not service.processing_lock.locked()
