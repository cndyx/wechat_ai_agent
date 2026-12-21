"""Text-only copies to existing iLink conversations, addressed by exact name."""
import os
from pathlib import Path
import re


CC_NOTICE = '【Bridge 抄送】请引用本条消息追问。\n'


def source_location(quote, *, session_id=None):
    """Locate the original turn without resuming or forwarding its session."""
    if session_id is None and quote.startswith(CC_NOTICE):
        # Only old sent records predate the cached source ID.
        match = re.match(r'来源：[^\n]+\n源对话 ID：([^\n]+)\n\n', quote[len(CC_NOTICE):])
        session_id = match[1] if match else ''
    if not isinstance(session_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', session_id):
        return ''
    if session_id.startswith('ses_'):
        return f'opencode session export --standalone {session_id}'
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    filename = f'rollout-*-{session_id}.jsonl'
    for folder, pattern in [('sessions', '*/*/*/' + filename), ('archived_sessions', filename)]:
        path = next((home / folder).glob(pattern), None)
        if path:
            return str(path)
    return ''


def _without_code(text):
    """Mask Markdown code while retaining offsets into the original reply."""
    lines, fence = [], ''
    for line in text.splitlines(keepends=True):
        marker = re.match(r'[ \t]*(?:>[ \t]*)*(`{3,}|~{3,})', line)
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not line[marker.end():].strip()):
                fence = ''
            lines.append(' ' * len(line))
        # Backtick fence info cannot itself contain backticks; this may be inline code.
        elif marker and (marker[1][0] != '`' or '`' not in line[marker.end():]):
            fence = marker[1]
            lines.append(' ' * len(line))
        elif line.startswith(('    ', '\t')):
            lines.append(' ' * len(line))
        else:
            lines.append(line)
    return re.sub(r'(?<![\\`])(`+)(?!`).*?(?<!`)\1(?!`)',
                  lambda match: ' ' * len(match[0]), ''.join(lines), flags=re.S)


def split_copies(text):
    """Return normal text, complete copies and errors without sending broken blocks."""
    body, copies, errors = [], [], []
    position, depth, content_start = 0, 0, 0
    name, valid = '', False
    markers = re.finditer(r'\[\[CC:([^\]\r\n]*)\]\]|\[\[/CC\]\]|\[\[CC:', _without_code(text))
    for marker in markers:
        if marker[0] != '[[/CC]]':
            if depth:
                valid = False
                errors.append((name, '抄送标记不能嵌套'))
            else:
                body.append(text[position:marker.start()])
                name = (marker[1] or '').strip()
                valid = bool(name)
                content_start = marker.end()
                if not valid:
                    errors.append((name, '抄送开始标记不完整或收件人为空'))
            depth += 1
        elif depth:
            depth -= 1
            if not depth:
                if valid:
                    content = text[content_start:marker.start()].strip()
                    if content:
                        copies.append((name, content))
                    else:
                        errors.append((name, '抄送正文为空'))
                position = marker.end()
        else:
            body.append(text[position:marker.start()])
            position = marker.end()
            errors.append(('', '抄送结束标记没有对应的开始标记'))
    if not depth:
        body.append(text[position:])
    elif valid:
        errors.append((name, '抄送标记未闭合'))
    return ''.join(body).strip(), copies, errors


def named_targets(accounts, sources):
    targets = {}

    def add(name, target):
        if name and target in sources and target.startswith('ilink:'):
            targets.setdefault(name, set()).add(target)

    for person in accounts.read():
        name = person['name'].strip()
        add(name, person.get('ilink_conversation', ''))
        personal = sources.get(person.get('wechat_id', ''))
        if personal:
            add(name, personal.reply_to)
    for source in sources.values():
        add(source.ilink_name, source.conversation)
    return targets
