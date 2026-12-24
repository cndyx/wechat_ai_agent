from pathlib import Path
from types import SimpleNamespace
import hashlib
import zipfile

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
    ('位置', '<msg><location/></msg>', '元数据为空'),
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


@pytest.mark.parametrize('subtype,dbtype', [(6, 6), (74, 6), (74, 74)])
async def test_file_cards_use_existing_downloader_and_reach_group_model(service, tmp_path, subtype, dbtype, media_sdk):
    cache = tmp_path / 'wechat' / 'msg' / 'file' / '2026-12'
    cache.mkdir(parents=True)
    path = cache / '气割.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('清单.txt', '气割测试资料')
    digest = hashlib.md5(path.read_bytes()).hexdigest()
    xml = (f'<msg><appmsg><type>{subtype}</type><title>气割.zip</title>'
           f'<appattach><totallen>{path.stat().st_size}</totallen><fileext>zip</fileext></appattach>'
           f'<md5>{digest}</md5></appmsg></msg>')
    row = dict(local_type=(dbtype << 32) | 49, content=xml, server_id=123, shard='shard2')
    db = SimpleNamespace(account_dir=str(tmp_path / 'wechat'),
        get_message_rows_for_media=lambda user, local_id: [row],
        get_message_row=lambda *a, **k: row)
    service.media = MediaReader(db, tmp_path / 'attachments')
    group_event(service, 'prepare')
    incoming = accept(raw(username='test@chatroom', type='文件/链接/卡片',
        content=xml, local_id=11, shard='shard2'), service.sources, service.self_id, service.settings.account)
    await service.handle(incoming)
    await service.handle(group_event(service, '/ai 读取附件'))
    request = service.adapter.calls[-1][1]
    assert len(request.input_attachments) == 1
    attachment = request.input_attachments[0]
    assert attachment.name == '气割.zip'
    assert Path(attachment.path).read_bytes() == path.read_bytes()
    assert type(service.media.downloader) is media_sdk.MediaDownloader
    assert row['content'] == xml  # Compatibility changes only a metadata copy.
    assert request.prompt.count(f'[已接收文件：气割.zip | {attachment.path}]') == 1
    assert '尚未解析正文' not in request.prompt


def test_file74_rejects_same_name_with_wrong_digest(tmp_path, media_sdk):
    cache = tmp_path / 'msg' / 'file'
    cache.mkdir(parents=True)
    (cache / '测试.txt').write_bytes(b'wrong')
    xml = card(74, '<md5>' + hashlib.md5(b'right').hexdigest() + '</md5>').replace('测试', '测试.txt')
    db = SimpleNamespace(account_dir=str(tmp_path), get_message_rows_for_media=lambda *_: [])
    reader = MediaReader(db, tmp_path / 'exports')
    text, files = reader.prepare('bad', 'room', dict(kind='文件', content=xml, local_id=9))
    assert not files and '校验未通过' in text
