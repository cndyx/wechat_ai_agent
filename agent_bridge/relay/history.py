"""Pending briefing messages and fixed snapshots, without persistent read cursors."""
from __future__ import annotations

from collections import Counter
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


def snapshot(paths, start, end, directory):
    """Freeze local pending records and read-only external records in the time range."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    manifest = dict(start=start, end=end, sources=[], gaps=[], records=0, read_errors=False)
    lower, upper = datetime.fromisoformat(start), datetime.fromisoformat(end)
    for index, path in enumerate(dict.fromkeys(Path(p).resolve() for p in paths)):
        key = str(path)
        try:
            with path.open('rb') as source:
                header_line = source.readline()
                header = json.loads(header_line)
                if header.get('type') != 'journal_start':
                    raise ValueError('Unsupported message history format')
                limit = path.stat().st_size
                if datetime.fromisoformat(header['recorded_at']) > lower:
                    manifest['gaps'].append(f"{key}：仅从 {header['recorded_at']} 开始记录，之前正文不可读取")
                target = directory / f'messages-{index + 1}.jsonl'
                count = 0
                with target.open('wb') as out:
                    out.write(header_line)
                    while source.tell() < limit:
                        line = source.readline(limit - source.tell())
                        if not line.endswith(b'\n'):
                            break
                        row = json.loads(line)
                        recorded = datetime.fromisoformat(row['recorded_at'])
                        if recorded <= upper and (index == 0 or recorded > lower):
                            out.write(line)
                            count += 1
                manifest['sources'].append(dict(journal=key, account=header['account'],
                    recorded_since=header['recorded_at'], file=str(target), records=count))
                manifest['records'] += count
        except (OSError, ValueError, KeyError) as exc:
            manifest['read_errors'] = True
            manifest['gaps'].append(f'{key}：无法完整读取（{type(exc).__name__}）')
    manifest['coverage_note'] = ('仅包含各日志实际接收的白名单消息、普通群背景、已路由企微追问、'
        '附件读取结果及模型回复。不是全部微信历史或全部企微群聊；服务停机、未记录的来源及不可读附件不宣称覆盖。'
        '同一 event_id 的 received/media/reply/delivery 是同一条处理链的不同记录，不重复计为业务进展。')
    write_json(directory / 'range.json', manifest)
    return manifest


def _rewrite_records(path, keep):
    """Rewrite synchronously, preserving the journal header and unfinished tail."""
    path = Path(path)
    temporary = path.with_suffix('.tmp')
    with path.open('rb') as source, temporary.open('wb') as target:
        header = source.readline()
        if json.loads(header).get('type') != 'journal_start':
            raise ValueError('Unsupported message history format')
        target.write(header)
        for line in source:
            if not line.endswith(b'\n') or keep(line):
                target.write(line)
    temporary.replace(path)


def consume_snapshot(local_path, manifest):
    """Remove only the copied local records; later appends and external files stay."""
    local_path = Path(local_path).resolve()
    source = next((item for item in manifest['sources']
                   if Path(item['journal']).resolve() == local_path), None)
    if source is None:
        return
    copied = Counter(Path(source['file']).read_bytes().splitlines(keepends=True))

    def keep(line):
        if copied[line]:
            copied[line] -= 1
            return False
        return True

    _rewrite_records(local_path, keep)


def discard_before(path, cutoff):
    """One-time legacy cleanup: discard complete records at or before cutoff."""
    boundary = datetime.fromisoformat(cutoff)
    _rewrite_records(path, lambda line: datetime.fromisoformat(json.loads(line)['recorded_at']) > boundary)
