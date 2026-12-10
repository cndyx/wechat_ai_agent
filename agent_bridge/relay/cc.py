"""Text-only copies to existing iLink conversations, addressed by exact name."""
import re


def split_copies(text):
    copies = []

    def take(match):
        copies.append((match[1].strip(), match[2].strip()))
        return ''

    body = re.sub(r'\[\[CC:([^\]\r\n]+)\]\](.*?)\[\[/CC\]\]', take, text, flags=re.S)
    if '[[CC:' in body or '[[/CC]]' in body:
        raise ValueError('抄送标记未配对')
    return body.strip(), copies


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
