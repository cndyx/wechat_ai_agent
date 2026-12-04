"""Append-only briefing evidence, not a work queue or delivery ledger."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from uuid import uuid4

CHINA = timezone(timedelta(hours=8))


def now_text():
    return datetime.now(CHINA).isoformat(timespec='microseconds')


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


class MessageHistory:
    def __init__(self, path, account):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists() or not self.path.stat().st_size:
            self.append('journal_start', journal_id=uuid4().hex, account=account)
        with self.path.open('r', encoding='utf-8') as file:
            self.header = json.loads(file.readline())
        if self.header.get('account') != account:
            raise ValueError('Message history belongs to another account')

    def append(self, kind, **data):
        record = dict(recorded_at=now_text(), type=kind, **data)
        with self.path.open('ab') as file:
            file.write((json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8'))


def snapshot(paths, cursors, start, end, directory):
    """Freeze complete lines at a byte boundary; later appends belong to the next run."""
    directory.mkdir(parents=True, exist_ok=True)
    manifest = dict(start=start, end=end, sources=[], gaps=[], records=0, read_errors=False)
    next_cursors = dict(cursors)
    for index, path in enumerate(dict.fromkeys(Path(p).resolve() for p in paths)):
        key = str(path)
        previous = cursors.get(key)
        try:
            with path.open('rb') as source:
                header = json.loads(source.readline())
                if header.get('type') != 'journal_start':
                    raise ValueError('Unsupported message history format')
                limit = path.stat().st_size
                offset = previous['offset'] if previous else 0
                if previous and (previous['journal_id'] != header['journal_id'] or offset > limit):
                    manifest['gaps'].append(f'{key}：记录已替换或截断，原区间可能缺失')
                    offset = 0
                if datetime.fromisoformat(header['recorded_at']) > datetime.fromisoformat(start):
                    manifest['gaps'].append(f"{key}：仅从 {header['recorded_at']} 开始记录，之前正文不可读取")
                source.seek(offset)
                target = directory / f'messages-{index + 1}.jsonl'
                count = 0
                with target.open('wb') as out:
                    while source.tell() < limit:
                        position = source.tell()
                        line = source.readline(limit - position)
                        if not line.endswith(b'\n'):
                            source.seek(position)
                            break
                        row = json.loads(line)
                        recorded = datetime.fromisoformat(row['recorded_at'])
                        if recorded > datetime.fromisoformat(end):
                            source.seek(position)
                            break
                        if recorded >= datetime.fromisoformat(start) or previous:
                            out.write(line)
                            count += 1
                    offset = source.tell()
                next_cursors[key] = dict(journal_id=header['journal_id'], offset=offset)
                manifest['sources'].append(dict(journal=key, account=header['account'],
                    recorded_since=header['recorded_at'], file=str(target), records=count,
                    start_offset=previous['offset'] if previous else 0, end_offset=offset))
                manifest['records'] += count
        except (OSError, ValueError, KeyError) as exc:
            manifest['read_errors'] = True
            manifest['gaps'].append(f'{key}：无法完整读取（{type(exc).__name__}）')
    manifest['coverage_note'] = ('仅包含各日志实际接收的白名单消息、普通群背景、已路由企微追问、'
        '附件读取结果及模型回复。不是全部微信历史或全部企微群聊；服务停机、未记录的来源及不可读附件不宣称覆盖。'
        '同一 event_id 的 received/media/reply/delivery 是同一条处理链的不同记录，不重复计为业务进展。')
    write_json(directory / 'range.json', manifest)
    return manifest, next_cursors
