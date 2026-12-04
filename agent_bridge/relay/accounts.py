"""Company account mapping. This file stores identities, never messages or credentials."""
from pathlib import Path
import re
import yaml


class Accounts:
    def __init__(self, path):
        self.path = Path(path) if path else None

    def read(self):
        if not self.path or not self.path.exists():
            return []
        data = yaml.safe_load(self.path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or not isinstance(data.get('people'), list):
            raise ValueError('账号表需要 people 列表')
        people = data['people']
        seen_wx, seen_wc = set(), set()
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
            if wx: seen_wx.add(wx)
            if wc: seen_wc.add(wc)
        return people

    def destination(self, wechat_id):
        return next((p.get('wecom_userid', '') for p in self.read()
                     if p.get('wechat_id') == wechat_id), '')

    def bind(self, identifier, userid):
        if not self.path:
            raise ValueError('请先在面板设置公司账号表路径')
        people = self.read()
        matches = [p for p in people if identifier in (p['name'], p.get('wechat_id'))]
        if len(matches) != 1:
            raise ValueError('请提供账号表内唯一的姓名或个人微信 ID')
        person = matches[0]
        if not person.get('wechat_id'):
            raise ValueError('此员工尚未登记个人微信 ID')
        if person.get('wecom_userid') not in ('', None, userid):
            raise ValueError('此员工已有其他企微账号，请在面板核对账号表后修改')
        if any(p is not person and p.get('wecom_userid') == userid for p in people):
            raise ValueError('此企微账号已绑定其他员工')
        if not re.fullmatch(r'[\w.\-]+', userid):
            raise ValueError('无效的企微 userid')
        person['wecom_userid'] = userid
        person['binding_source'] = '企微机器人私聊 /bind 自主绑定'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix('.yaml.tmp')
        temp.write_text(yaml.safe_dump({'people': people}, allow_unicode=True, sort_keys=False), encoding='utf-8')
        temp.replace(self.path)
        return person
