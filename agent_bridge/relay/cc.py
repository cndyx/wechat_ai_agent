"""Text-only copies to existing iLink conversations, addressed by exact name."""
import re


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
                errors.append('抄送标记不能嵌套')
            else:
                body.append(text[position:marker.start()])
                name = (marker[1] or '').strip()
                valid = bool(name)
                content_start = marker.end()
                if not valid:
                    errors.append('抄送开始标记不完整或收件人为空')
            depth += 1
        elif depth:
            depth -= 1
            if not depth:
                if valid:
                    copies.append((name, text[content_start:marker.start()].strip()))
                position = marker.end()
        else:
            body.append(text[position:marker.start()])
            position = marker.end()
            errors.append('抄送结束标记没有对应的开始标记')
    if depth:
        errors.append('抄送标记未闭合')
    else:
        body.append(text[position:])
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
    # Existing panel labels use the exact form “姓名 iLink 微信”.
    for source in sources.values():
        if source.label.endswith(' iLink 微信'):
            add(source.label.removesuffix(' iLink 微信').strip(), source.conversation)
    return targets
