from pathlib import Path
from types import SimpleNamespace
import json
import hashlib

import pytest
from PIL import Image

from agent_bridge.relay.media import MediaReader, forward_text, xml_root
from agent_bridge.relay.service import accept
from tests.test_relay import config, service, raw
from tests.test_relay_context import group_event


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


@pytest.mark.parametrize('xml', ['<!DOCTYPE x><x/>', '<!ENTITY x "foo"><x/>', 'x' * 2_000_001])
def test_reject_unsupported_xml(xml):
    with pytest.raises(ValueError):
        xml_root(xml)


def test_file_and_image_export_pass_exact_identity(tmp_path):
    calls = []
    def download(user, local_id, **kwargs):
        calls.append((user, local_id, kwargs['shard']))
        path = Path(kwargs['save_dir']) / 'local.png'
        Image.new('RGB', (2, 2)).save(path)
        return str(path)
    reader = MediaReader(None, tmp_path, SimpleNamespace(download_image=download, download_file=download))
    reader.keys = (b'0' * 16, 0)
    for kind, content, expected in [('图片', '', 'image'), ('文件/链接/卡片', card(6), 'file')]:
        text, attachments = reader.prepare(expected, 'group', dict(kind=kind, content=content, local_id=7, shard='shard2'))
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
    service.media.keys = (b'0' * 16, 0)
    event = accept(raw(username='test@chatroom', type='图片', content='sensitive raw xml'),
                   service.sources, service.self_id, service.settings.account)
    await service.handle(event)
    assert not service.adapter.calls
    await service.handle(group_event(service, '/ai 描述图片'))
    request = service.adapter.calls[0][1]
    assert len(request.input_attachments) == 1
    assert request.input_attachments[0].kind == 'image'
    assert 'sensitive raw xml' not in request.prompt
    assert json.dumps(request.input_attachments[0].path) in request.prompt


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
    downloader = SimpleNamespace(download_forward_files=lambda *a, **k: {}, decrypt_image=lambda *a: data)
    reader = MediaReader(SimpleNamespace(account_dir=cache.parent), tmp_path / 'exports', downloader)
    reader.keys = ('0' * 16, 0)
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
