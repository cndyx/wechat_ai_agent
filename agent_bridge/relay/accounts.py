"""Company account mapping. This file stores identities, never messages or credentials."""
from pathlib import Path
import re
import yaml

from .settings import is_group


class Accounts:
    def __init__(self, path):
        self.path = Path(path) if path else None

    def identity(self, conversation, display_name=''):
        if conversation.startswith('ilink:'):
            channel, key, identifier = 'iLink 微信', 'ilink_conversation', conversation
        elif conversation.startswith('wecom:'):
            channel, key, identifier = '企业微信', 'wecom_userid', conversation.removeprefix('wecom:')
        else:
            channel, key, identifier = '个人微信', 'wechat_id', conversation
        person = next((p for p in self.read() if identifier and p.get(key) == identifier), {})
        identity = {'渠道': channel, '渠道标识': identifier}
        if person.get('name'):
            identity['姓名'] = person['name']
        elif display_name:
            identity['显示名'] = display_name
        return identity

    def read(self):
        if not self.path or not self.path.exists():
            return []
        data = yaml.safe_load(self.path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or not isinstance(data.get('people'), list):
            raise ValueError('账号表需要 people 列表')
        people = data['people']
        seen_wx, seen_wc, seen_ilink = set(), set(), set()
        for p in people:
            if not isinstance(p, dict) or not isinstance(p.get('name'), str):
                raise ValueError('账号表每人需要 name')
            wx, wc = p.get('wechat_id', ''), p.get('wecom_userid', '')
            if not isinstance(wx, str) or not isinstance(wc, str):
                raise ValueError('账号标识必须为字符串')
            if wx and (not wx.startswith('wxid_') or wx in seen_wx):
                raise ValueError('个人微信账号无效或重复')
            if wc and (not re.fullmatch(r'[\w.\-]+', wc) or wc in seen_wc):
                raise ValueError('企业微信 userid 无效或重复；不可使用 @openim 标识')
            ilink = p.get('ilink_conversation', '')
            if not isinstance(ilink, str) or (ilink and (not re.fullmatch(r'ilink:\S+', ilink) or ilink in seen_ilink)):
                raise ValueError('iLink 会话标识无效或重复')
            if ilink: seen_ilink.add(ilink)
            if wx: seen_wx.add(wx)
            if wc: seen_wc.add(wc)
        return people


def source_identity(accounts, sources, user, display_name=""):
    identity = accounts.identity(user, display_name)
    if user.startswith('ilink:') and '姓名' not in identity:
        names = {accounts.identity(wxid).get('姓名') for wxid, source in sources.items()
                 if wxid.startswith('wxid_') and source.reply_to == user} - {None}
        if not names and user in sources and sources[user].ilink_name:
            names.add(sources[user].ilink_name)
        if len(names) == 1:
            identity.pop('显示名', None)
            identity['姓名'] = names.pop()
    return identity


def session_instructions(settings, accounts, sources, user):
    info = ''
    if not is_group(user):
        identity = source_identity(accounts, sources, user)
        info = settings.added('session_info', user,
            session=dict(owner=identity.get('姓名', '未登记姓名')),
            channel=dict(name=identity['渠道'], id=identity['渠道标识']))
    return settings.prompt_for(user, sources[user].instructions, session_info=info)
