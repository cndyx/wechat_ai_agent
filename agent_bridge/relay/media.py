"""Prepare private chat attachments and read local WeChat media without driving the UI."""
from __future__ import annotations

import logging
import hashlib
import io
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from agent_bridge.models import Attachment

log = logging.getLogger(__name__)


class AttachmentTooLarge(ValueError):
    pass


def store_attachment(directory, index, plain, kind, filename, *, limit_mib=30):
    """Store bytes or move a decrypted temporary file, using a generated name on disk."""
    staged = isinstance(plain, Path)
    size = plain.stat().st_size if staged else len(plain)
    if not size:
        raise ValueError('Invalid attachment size')
    if size > limit_mib * 1024 * 1024:
        raise AttachmentTooLarge(f'Attachment exceeds {limit_mib} MiB')
    directory.mkdir(parents=True, exist_ok=True)
    if kind == 'image':
        from PIL import Image
        path = directory / f'{index}.png'
        output = plain.with_suffix('.png') if staged else path
        with Image.open(plain if staged else io.BytesIO(plain)) as image:
            image.save(output, 'PNG')
        if staged:
            output.replace(path)
        name = path.name
    else:
        name = str(filename or 'file').replace('\\', '/').rsplit('/', 1)[-1]
        suffix = Path(name).suffix
        if len(suffix) > 12 or not suffix[1:].isalnum(): suffix = '.bin'
        path = directory / (str(index) + suffix)
        if staged:
            plain.replace(path)
        else:
            path.write_bytes(plain)
    return dict(kind=kind, name=name, path=str(path.resolve()))


def xml_root(text):
    if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
        raise ValueError('Unsupported XML declaration')
    return ET.fromstring(text)


def forward_text(app, image_reader=None):
    """Flatten text and identify unsupported entries without treating summaries as bodies."""
    record = app.findtext('recorditem')
    if not record:
        return '[合并转发：缺少记录正文，未读取]'
    lines = ['合并转发：' + (app.findtext('title') or '聊天记录')]
    count = 0
    def walk(root, depth):
        nonlocal count
        for item in root.findall('./datalist/dataitem'):
            count += 1
            kind = item.get('datatype', '')
            who = item.findtext('sourcename') or item.findtext('dataitemsource/realchatname') or '未知发送者'
            when = item.findtext('sourcetime') or ''
            label = f'{who} {when}'.strip()
            if kind == '1':
                value = item.findtext('datadesc') or item.findtext('datatitle') or '[空文字]'
                lines.append(f'{label}: {value}')
            elif kind == '2' and image_reader is not None:
                lines.append(f'{label}: {image_reader(item, count)}')
            elif kind == '17':
                lines.append(f'{label}: [嵌套聊天记录]')
                nested = item.find('recordinfo')
                if nested is None:
                    value = item.findtext('recorditem') or item.findtext('datadesc') or ''
                    try:
                        nested = xml_root(value)
                    except (ET.ParseError, ValueError):
                        pass
                if nested is not None:
                    walk(nested, depth + 1)
                else:
                    lines.append('[嵌套记录未展开]')
            else:
                title = item.findtext('datatitle') or ''
                kind_name = {'2': '图片', '3': '语音', '4': '视频', '8': '文件'}.get(kind, '附件/卡片')
                lines.append(f'{label}: [{kind_name}：{title}；正文未读取]')
    walk(xml_root(record), 0)
    if count == 0:
        lines.append('[未提取到记录项，不以摘要代替正文]')
    return '\n'.join(lines)


class MediaReader:
    def __init__(self, db, root, downloader=None, forward_instructions=None):
        from .settings import AddedPrompts
        self.forward_instructions = AddedPrompts.forward_record if forward_instructions is None else forward_instructions
        self.db, self.root = db, Path(root).resolve()
        self.downloader = downloader
        self.keys = None

    def _downloader(self):
        if self.downloader is None:
            from wechatauto import MediaDownloader
            class FileCardDownloader(MediaDownloader):
                def _file_info(self, row):
                    # WeChat stores type-74 cards as ordinary file rows. The installed
                    # downloader supports their fields, but only accepts XML type 6.
                    row = dict(row)
                    for field in ('content', 'compress_content'):
                        content = row.get(field)
                        if isinstance(content, bytes):
                            content = self.db._friendly_content(content, '文件')
                        if not isinstance(content, str) or '<' not in content:
                            continue
                        try:
                            root = xml_root(content[content.index('<'):])
                        except (ET.ParseError, ValueError):
                            continue
                        app = root if root.tag == 'appmsg' else root.find('appmsg')
                        if app is not None and app.findtext('type') == '74':
                            app.find('type').text = '6'
                            row[field] = ET.tostring(root, encoding='unicode')
                    return super()._file_info(row)
            self.downloader = FileCardDownloader(self.db, save_dir=str(self.root), image_key_scan_timeout=0)
        return self.downloader

    def _keys(self):
        if self.keys:
            return self.keys
        downloader = self._downloader()
        derived = downloader._derive_cfg_key()
        if derived:
            self.keys = derived
            return derived
        # Read the small process configuration seed; do not enter a full memory scan.
        from wechatauto.db import extract_image_key_seed
        for pid in self.db._find_weixin_pids():
            seed = extract_image_key_seed(pid)
            if seed:
                cfg, digest = seed
                key = digest[:16] if digest else downloader.derive_image_keys(cfg, self.db.wxid)[0]
                if downloader._validate_key(key):
                    self.keys = (key, cfg & 0xff)
                    return self.keys
        cached = downloader._load_persisted_key()
        if cached:
            self.keys = (cached, None)
            return self.keys
        raise ValueError('Image key unavailable')

    def _attachment(self, path, directory, kind, name=None):
        path = Path(path).resolve()
        if not path.is_relative_to(directory.resolve()) or not path.is_file():
            raise ValueError('Media path outside cache')
        if kind == 'image':
            from PIL import Image
            with Image.open(path) as image:
                image.verify()
        return Attachment(kind=kind, name=name or path.name, path=str(path))

    def _forward_image(self, item, index, directory, cache_files):
        """Match an existing local record image by digest; never fetch a CDN URL."""
        from PIL import Image
        hashes = [(item.findtext(tag) or '').lower() for tag in ('fullmd5', 'thumbfullmd5')]
        hashes = [value if re.fullmatch(r'[0-9a-f]{32}', value) else '' for value in hashes]
        for tier, expected in zip(('图片', '缩略图'), hashes):
            if not expected:
                continue
            for path in cache_files:
                try:
                    # Plain record caches can have opaque names. Size narrows the lookup;
                    # the content digest, not a filename or size alone, establishes identity.
                    size = item.findtext('datasize' if tier == '图片' else 'thumbsize')
                    named = expected in path.name.lower() or (
                        bool(item.get('dataid')) and item.get('dataid') in path.name)
                    if not named and (not size or path.stat().st_size != int(size)):
                        continue
                    data = path.read_bytes()
                    if hashlib.md5(data).hexdigest() != expected:
                        if not named:
                            continue
                        key, xor = self._keys()
                        data = self._downloader().decrypt_image(str(path), key, xor)
                    if hashlib.md5(data).hexdigest() != expected:
                        continue
                    with Image.open(io.BytesIO(data)) as image:
                        image.load()
                        output = directory / f'forward-image-{index}.png'
                        image.save(output, format='PNG')
                    return self._attachment(output, directory, 'image'), tier
                except Exception as exc:
                    log.debug('Forward image candidate unavailable: type=%s', type(exc).__name__)
        return None, None

    def prepare(self, event_id, user, data):
        kind = data['kind']
        directory = self.root / event_id
        try:
            directory.mkdir(parents=True, exist_ok=True)
            args = dict(save_dir=str(directory), shard=data.get('shard'))
            if kind == '图片':
                key, xor = self._keys()
                path = self._downloader().download_image(user, data['local_id'],
                    aes_key=key, xor_key=xor, tier='best', **args)
                if not path:
                    return '[图片：本地缓存不可用，未读取图片内容]', ()
                attachment = self._attachment(path, directory, 'image')
                stem = Path(path).stem
                label = '[原图]' if stem.endswith('_h') else '[缩略图]' if stem.endswith('_thumb') else '[图片]'
                return label, (attachment,)
            root = xml_root(data['content'])
            if kind == '位置':
                location = root.find('location')
                if location is None:
                    return '[位置：缺少位置元数据，未读取]', ()
                fields = [('名称', 'poiname'), ('地址', 'label'), ('纬度', 'x'), ('经度', 'y')]
                lines = [f'{label}：{location.get(key).strip()}' for label, key in fields
                         if location.get(key, '').strip()]
                return ('[位置]\n' + '\n'.join(lines) if lines else '[位置：元数据为空，未读取]'), ()
            app = root.find('appmsg')
            if app is None:
                return '[文件/卡片：缺少元数据，正文未读取]', ()
            subtype = app.findtext('type')
            title = app.findtext('title') or '未命名'
            if subtype == '19':
                images = []
                cache_files = None
                def read_image(item, index):
                    nonlocal cache_files
                    if cache_files is None:
                        base = Path(self.db.account_dir)
                        cache_files = [p for sub in ('msg', 'cache', 'temp')
                            for p in (base / sub).rglob('*') if p.is_file()]
                    attachment, tier = self._forward_image(item, index, directory, cache_files)
                    if attachment:
                        images.append(attachment)
                        return f'[图片附件：{attachment.name}；本地{tier}]'
                    return '[图片：本地缓存缺失或校验未通过，内容未读取]'
                text = forward_text(app, read_image)
                path = directory / 'forward.txt'
                path.write_text(text, encoding='utf-8')
                attachments = [self._attachment(path, directory, 'file', '合并转发文字记录.txt'), *images]
                notes = []
                try:
                    manifest = self._downloader().download_forward_files(user, data['local_id'], **args)
                    for item in (manifest or {}).get('files', []):
                        if item.get('md5_ok'):
                            attachments.append(self._attachment(item['path'], directory, 'file', item.get('title')))
                        else:
                            notes.append('[记录内文件校验未通过，正文未读取]')
                    if (manifest or {}).get('missing'):
                        notes.append('[部分记录内文件未下载或校验失败，正文未读取]')
                except Exception as exc:
                    log.warning('Forward files unavailable: type=%s', type(exc).__name__)
                    notes.append('[记录内文件导出失败，正文未读取]')
                return '\n'.join(notes + [text[:800], self.forward_instructions]), tuple(attachments)
            if subtype in {'6', '74'}:
                path = self._downloader().download_file(user, data['local_id'], **args)
                if not path and subtype == '74':
                    # Type 74 can be filtered out before the dependency reads XML.
                    # Use the received card's metadata to locate the same local file.
                    downloader = self._downloader()
                    info = downloader._file_info({'content': data['content'], 'server_id': 0})
                    if info:
                        name, size, digest = info
                        stem, ext = Path(name).stem, Path(name).suffix
                        family = re.compile(re.escape(stem) + r'(?:\([1-9][0-9]*\))?' + re.escape(ext))
                        for candidate in (Path(self.db.account_dir) / 'msg' / 'file').rglob('*'):
                            if (digest and candidate.is_file() and family.fullmatch(candidate.name)
                                    and downloader._file_matches(str(candidate), size, digest)):
                                destination = directory / name
                                shutil.copyfile(candidate, destination)
                                if downloader._file_matches(str(destination), size, digest):
                                    path = str(destination)
                                break
                if not path:
                    return f'[文件：{title}；本地未下载或校验未通过，正文未读取]', ()
                attachment = self._attachment(path, directory, 'file', title)
                return '[文件]', (attachment,)
            lines = [f'[卡片：{title}；类型{subtype or "未知"}]']
            for label, tag in [('说明', 'des'), ('内容', 'content'), ('链接', 'url')]:
                value = (app.findtext(tag) or '').strip()
                if value:
                    lines.append(f'{label}：{value}')
            if len(lines) == 1:
                lines.append('[卡片未提供说明、内容或链接]')
            return '\n'.join(lines), ()
        except Exception as exc:
            log.warning('Media unavailable: id=%s type=%s', event_id[:12], type(exc).__name__)
            return f'[{kind}：已收到，但读取失败，正文未提供]', ()
