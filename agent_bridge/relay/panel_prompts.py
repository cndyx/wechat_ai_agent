"""Shared editor for Bridge messages, prompts and default roles."""
from __future__ import annotations

import json

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, Qt
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPlainTextEdit, QPushButton, QSizePolicy, QStackedWidget, QTabBar, QVBoxLayout, QWidget)

from .messages import DIALOG_LABELS, MENU_LABELS, MESSAGE_EXAMPLES, MESSAGE_HINTS, MESSAGE_LABELS
from .settings import (MODEL_LABELS, AddedPrompts, Settings, prompt_error, prompt_fields,
                       render_template)


ROLES = {
    'private_instructions': ('公司私聊 <role.private>', 'iLink 和企微私聊的默认角色。\n来源的独立提示词可覆盖此角色。'),
    'instructions': ('群聊 <role.group>', '群聊和每日简报的默认角色。'),
    'general_instructions': ('通用助手 <role.general>', '用于非公司业务。\n在独立提示词中用 <role.general> 引用。'),
}
BASE = 'base_instructions'
HINTS = {
    BASE: '新会话的基础输入，不会触发 LLM 回复。\n<session.info> 仅私聊有值。<role.effective> 取实际生效的角色与独立提示词。可在「来源与会话」预览。',
    **MESSAGE_HINTS,
    'protocol': '用于向 LLM 说明运行环境。\n留空不附加。',
    'request_with_files': '同时收到附件和文字请求时，按此格式组合。\n<message.attachments> 使用“附件说明”逐行生成。',
    'personal_request': '将个人微信资料和当前请求一并交给模型。\n<message.text> 包含当前请求及其附件。',
    'cc_followup': '将抄送来源提示与当前请求一同提交。\n仅在抄送来源核验通过后附加。',
    'personal_files': '组合本次请求和随附文件。\n有个人微信资料时，先组合再加入微信资料。',
    'quote_missing': 'iLink 引用没有原文、已缓存正文或可用摘要时显示。',
    'media_unavailable': '个人微信、iLink 或企微的媒体无法读取时，注明类型和原因。',
    'welcome': '新 iLink 扫码接入或私聊 /new 后自动交给模型的指令。\n留空禁用自动问候，仍发送使用提示。',
    'attachments': '每个文件套用一次，按接收顺序换行。\n<file.display_name> 是消息显示名。\n<file.path> 是本地完整路径。\n<file.type> 是文件类型。图片直接提交，不列路径。',
    'personal_background': '个人微信私聊转入的资料。\n<source.materials> 包含文字、图片计数和文件。换行时沿用占位符前的缩进。',
    'personal_source': '多个个人微信来源同时有资料时，按来源分别套用。\n<source.name> 是来源名称。',
    'image_summary': '个人微信连续图片的数量和清晰度。\n<image.quality> 为原图、图片或缩略图。',
    'session_info': '新会话开始时发送的身份标识。',
    'sender': '个人微信群和企微群中发起明确请求的人。\n<sender.identity> 是身份 JSON，<sender.name> 是姓名或显示名，<sender.id> 是渠道标识。',
    'ilink_quote': 'iLink 引用的原文。\n引用来源核验独立于此格式。',
    'ilink_quoted_request': '将同一条消息中的用户文字和引用背景组合。\n<message.quote> 已包含引用背景格式。',
    'ilink_voice': 'iLink 和企微语音转写为文字后的发送格式。',
    'cc_source': '仅在抄送来源核验通过时附加。\n<cc.location> 是 Codex 记录路径或 OpenCode 导出命令。',
    'group_explicit': '个人微信群的前缀请求和企微群的 @机器人 请求使用这段后缀。',
    'idle_request': '个人微信群静默 3 分钟后处理积累的消息。\n留空不会停止巡检。',
    'group_background': '个人微信群明确请求或静默巡检时附加的背景。\n<group.records> 是本轮群聊记录 JSON。',
    'wecom_followup': '企微群聊引用追问。\n<message.quote> 和 <message.text> 是含引号的 JSON 字符串。',
    'forward_header': '合并转发记录的第一行。\n标题取自微信卡片。',
    'forward_line': '每条记录的发送者、时间和正文。\n时间有值时自带前导空格。',
    'forward_image': '合并转发内已提取的图片。\n清晰度为图片或缩略图。',
    'forward_item': '转发记录内文件、语音、视频等附件的文字占位。',
    'forward_summary': '拼接合并转发的摘要和读取提示。\n依次列出文件异常、正文前 800 字和读取提示。',
    'wechat_location': '微信位置。\n名称、地址、纬度、经度按“位置与卡片逐项格式”逐行填入。',
    'wechat_card': '微信卡片。\n说明、内容和链接按“位置与卡片逐项格式”逐行填入。',
    'wechat_field': '微信位置和卡片的每个非空字段。\n字段名和字段值来自该条消息。',
    'wechat_file_pending': '文件卡片仍在等待本机微信下载时使用。',
    'wechat_file_missing': '文件未下载或校验未通过时使用。',
    'forward_record': '提示模型从随附的文本文件读取完整记录。',
    'daily_request': '生成简报时使用。\n<briefing.range_file> 是消息范围清单的完整路径。',
    'window_role': '独立运维会话的角色提示词。',
    'window_request': '微信独立窗口未能自动打开时交给运维会话的指令。',
}
GROUPS = {'对话': DIALOG_LABELS, '提示词': MODEL_LABELS, '菜单': MENU_LABELS}
SCENES = {key: (label, HINTS[key]) for group in GROUPS.values() for key, label in group.items()}
EXAMPLES = {
    'record': dict(title='项目群聊天记录', notes='[部分记录内文件未下载或校验失败，正文未读取]',
                   excerpt='合并转发：项目群聊天记录\n张三 10:30: 请核对交期。', hint='转发文字较长时请读取随附forward.txt；不要以摘要冒充完整记录'),
    'location': dict(fields='名称：工业园\n地址：示例路 12 号'),
    'card': dict(title='订单详情', type='5', fields='说明：订单已发货\n链接：https://example.org/order'),
    'field': dict(label='名称', value='工业园'),
    'bridge': dict(protocol=AddedPrompts.protocol),
    'role': dict(effective='协助处理公司项目。'),
    'file': dict(display_name='装箱单.pdf', name='0.pdf', path=r'C:\资料\0.pdf', type='文件', reason='下载失败'),
    'source': dict(name='张三', materials='[2 张图片]\n请查收照片。'),
    'image': dict(count=2, quality='原图'),
    'session': dict(owner='张三', info='会话所属人：张三'),
    'channel': dict(name='iLink 微信', id='ilink:账号:联系人'),
    'sender': dict(name='张三', id='zhangsan', identity='{"姓名": "张三", "渠道": "企业微信", "渠道标识": "zhangsan"}'),
    'message': dict(time=' 10:30', text='核对交期。', quote='预计周五交货。', transcript='核对装箱单。', attachments=r'[装箱单.pdf|C:\资料\0.pdf]'),
    'cc': dict(location=r'C:\记录\对话.jsonl', hint=r'已核对抄送来源。原对话见 C:\记录\对话.jsonl'),
    'group': dict(records='[{"text": "预计周五交货。"}]'),
    'briefing': dict(range_file=r'C:\简报\range.json'),
}
for group, fields in MESSAGE_EXAMPLES.items():
    EXAMPLES.setdefault(group, {}).update(fields)


class HelpIcon(QLabel):
    def __init__(self, text=''):
        super().__init__('?')
        self.setObjectName('helpIcon')
        self.setFixedSize(18, 18)
        self.setAlignment(Qt.AlignCenter)
        self.setCursor(Qt.WhatsThisCursor)
        self.setAccessibleName('使用说明')
        self.popup = QLabel(self, Qt.ToolTip | Qt.FramelessWindowHint |
                           Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus)
        self.popup.setAttribute(Qt.WA_ShowWithoutActivating)
        self.popup.setTextFormat(Qt.PlainText)
        self.popup.setObjectName('helpPopup')
        self.setToolTip(text)

    def event(self, event):
        kind = event.type()
        if kind == QEvent.ToolTip:
            return True  # Suppress Qt's delayed second tooltip.
        if kind == QEvent.Enter or (kind == QEvent.ToolTipChange and self.popup.isVisible()):
            self.show_hint()
        elif kind in (QEvent.Leave, QEvent.Hide):
            self.popup.hide()
        return super().event(event)

    def show_hint(self):
        text = self.toolTip()
        if not text:
            self.popup.hide()
            return
        popup = self.popup
        area = self.screen().availableGeometry()
        popup.setText(text)
        popup.setWordWrap(False)
        width = min(popup.sizeHint().width(), 440, area.width())
        popup.setWordWrap(True)
        popup.resize(width, popup.heightForWidth(width))
        pos = self.mapToGlobal(QPoint(0, 0))
        x = min(pos.x(), area.right() + 1 - popup.width())
        y = pos.y() + self.height() + 5
        if y + popup.height() > area.bottom() + 1:
            y = pos.y() - popup.height() - 5
        popup.move(max(area.left(), x), max(area.top(), y))
        popup.show()


def help_icon(text=''):
    return HelpIcon(text)


class UsageLabel(QLabel):
    """Show the first line in the header and the remaining lines on hover."""

    def __init__(self, hint='', *, icon=None):
        super().__init__()
        self.icon = icon
        self.setObjectName('hint')
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.set_usage(hint)

    def set_usage(self, hint):
        self.usage, _, self.extra = hint.partition('\n')
        self._fit()

    def _fit(self):
        fits = self.fontMetrics().horizontalAdvance(self.usage) <= self.width()
        self.setText(self.usage if fits else '')
        if self.icon is not None:
            popup = self.extra if fits else '\n'.join(filter(None, (self.usage, self.extra)))
            self.icon.setToolTip(popup)
            self.icon.setVisible(bool(popup))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class PromptBrowser(QWidget):
    def __init__(self, changed, *, roles=False):
        super().__init__()
        self.role_editors = {}
        self.entries = ROLES if roles else SCENES
        self.defaults = Settings if roles else AddedPrompts
        name = '角色提示词' if roles else '提示词与消息'
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(22)
        left = QVBoxLayout()
        left.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索名称或正文' if roles else '跨组搜索名称、正文或变量')
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName('搜索' + name)
        self.search.setFixedWidth(220)
        left.addWidget(self.search)
        if not roles:
            self.scope = QTabBar()
            self.scope.setObjectName('promptScope')
            self.scope.setAccessibleName('模板分组')
            self.scope.setFixedWidth(220)
            for title in GROUPS:
                self.scope.addTab(title)
            self.scope.currentChanged.connect(self.filter)
            left.addWidget(self.scope)
        self.items = QListWidget()
        self.items.setFixedWidth(220)
        self.items.setAccessibleName(name + '列表')
        self.items.setObjectName('promptList')
        self.items.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        left.addWidget(self.items, 1)
        self.total = QLabel()
        self.total.setObjectName('hint')
        left.addWidget(self.total)
        layout.addLayout(left)
        right = QVBoxLayout()
        right.setSpacing(10)
        layout.addLayout(right, 1)
        header = QHBoxLayout()
        self.title = QLabel()
        self.title.setObjectName('heading')
        self.help = help_icon()
        self.usage = UsageLabel(icon=self.help)
        header.addWidget(self.title)
        header.addWidget(self.help)
        header.addWidget(self.usage, 1)
        self.audience = QLabel()
        self.audience.setObjectName('promptAudience')
        header.addWidget(self.audience)
        right.addLayout(header)
        self.fields = QLabel()
        self.fields.setWordWrap(True)
        self.fields.setTextFormat(Qt.RichText)
        self.fields.linkActivated.connect(self.insert_field)
        right.addWidget(self.fields)
        self.stack = QStackedWidget()
        self.stack.setMinimumHeight(158)
        right.addWidget(self.stack, 1)
        self.editors = {}
        self.rows = {}
        self.saved = {}
        for key in self.entries:
            label = self.entries[key][0]
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, key)
            self.items.addItem(item)
            self.rows[key] = item
            editor = QPlainTextEdit()
            editor.setAccessibleName(label)
            editor.setObjectName('promptBody')
            editor.document().setDocumentMargin(8)
            self.stack.addWidget(editor)
            self.editors[key] = editor
            if not roles:
                editor.setPlaceholderText('留空禁用自动问候' if key == 'welcome' else
                                          '输入模板，点击上方变量插入' if prompt_fields(key) else '留空时省略这段文字')
            editor.textChanged.connect(changed)
            editor.textChanged.connect(self.update_editor)
        self.empty = QLabel()
        self.empty.setAlignment(Qt.AlignCenter)
        self.stack.addWidget(self.empty)
        self.sample_title = QLabel('效果示例')
        self.sample_title.setObjectName('hint')
        right.addWidget(self.sample_title)
        self.sample = QPlainTextEdit()
        self.sample.setAccessibleName('效果示例')
        self.sample.setReadOnly(True)
        self.sample.setObjectName('promptSample')
        self.sample.setMaximumHeight(146)
        right.addWidget(self.sample)
        actions = QHBoxLayout()
        self.detail = QLabel()
        self.detail.setObjectName('hint')
        actions.addWidget(self.detail, 1)
        self.restore = QPushButton('还原已保存')
        self.restore.clicked.connect(lambda: self.editor.setPlainText(self.saved[self.key]))
        self.reset = QPushButton('恢复默认')
        self.reset.clicked.connect(lambda: self.editor.setPlainText(getattr(self.defaults, self.key)))
        actions.addWidget(self.restore)
        actions.addWidget(self.reset)
        right.addLayout(actions)
        self.items.currentRowChanged.connect(self.select)
        self.search.textChanged.connect(lambda: self.filter(searching=True))
        self.items.setCurrentRow(0)
        self.filter()

    @property
    def key(self):
        item = self.items.currentItem()
        return item.data(Qt.UserRole) if item else None

    @property
    def editor(self):
        return self.stack.currentWidget()

    def filter(self, *, searching=False):
        query = self.search.text().strip().casefold()
        matches, names = set(), set()
        for key, item in self.rows.items():
            if not query or query in item.text().casefold() or (key == BASE and query in 'baseinstructions'):
                matches.add(key)
                if searching and query:
                    names.add(key)
                continue
            fields = prompt_fields(key) if self.defaults is AddedPrompts else ()
            if query in ' '.join((key, self.editors[key].toPlainText(), *fields)).casefold():
                matches.add(key)

        preferred = names or matches
        if self.defaults is AddedPrompts:
            groups = [matches.intersection(keys) for keys in GROUPS.values()]
            index = self.scope.currentIndex()
            if preferred and not preferred & groups[index]:
                index = next(i for i, hits in enumerate(groups) if preferred & hits)
            with QSignalBlocker(self.scope):
                for i, (title, hits) in enumerate(zip(GROUPS, groups)):
                    self.scope.setTabText(i, f'{title} {len(hits)}' if query else title)
                    self.scope.setTabEnabled(i, bool(hits) or not matches)
                self.scope.setCurrentIndex(index)
            matches = groups[index]
        for key, item in self.rows.items():
            item.setHidden(key not in matches)
        choices = preferred & matches
        if self.key not in choices:
            self.items.setCurrentItem(next((row for key, row in self.rows.items() if key in choices), None))
        if not matches:
            self.empty.setText('没有匹配的内容，请更换关键词。')
        self.total.setText(f'匹配 {len(matches)} 项' if query else f'{len(matches)} 项可编辑')

    def insert_field(self, name):
        self.editor.insertPlainText(f'<{name}>')
        self.editor.setFocus()

    def select(self, index):
        key = self.key
        self.stack.setCurrentWidget(self.editors.get(key, self.empty))
        self.title.setText(self.entries[key][0] if key else '搜索结果')
        self.audience.setVisible(bool(key) and self.defaults is AddedPrompts)
        self.audience.setText('发给用户' if key in MESSAGE_LABELS else '发给模型')
        self.usage.set_usage(self.entries[key][1] if key else '')
        fields = prompt_fields(key) if key in self.editors and self.defaults is AddedPrompts else []
        self.fields.setText('点击插入　' + '　'.join(
            f'<a style="color:#08766e" href="{name}">&lt;{name}&gt;</a>' for name in fields))
        for widget in (self.fields, self.sample_title, self.sample):
            widget.setVisible(bool(fields))
        self.restore.setVisible(key in self.editors)
        self.reset.setVisible(key in self.editors)
        self.update_editor()

    def mark_saved(self, values):
        self.saved = {key: values[key] for key in self.editors}
        self.filter()
        self.update_editor()

    def update_editor(self):
        key = self.key
        if not key:
            self.detail.clear()
            return
        text = self.editor.toPlainText()
        changed = self.saved.get(key, '') != text
        self.restore.setEnabled(changed)
        self.reset.setEnabled(text != getattr(self.defaults, key))
        error = prompt_error(key, text) if self.defaults is AddedPrompts else ''
        self.detail.setText(error or f'{len(text)} 字    ' + ('未保存' if changed else '已保存'))
        self.detail.setStyleSheet('color:#a44d09' if error else '')
        if self.defaults is AddedPrompts and prompt_fields(key):
            self.sample_title.setText('模板提示' if error else '效果示例')
            self.sample.setPlainText(error or self.preview(key, text))

    def preview(self, key, text):
        if key in MESSAGE_LABELS:
            values = EXAMPLES
            if key in ('bind_command', 'command_identity'):
                values = dict(EXAMPLES, source=dict(id='ilink:账号:联系人'))
            elif key == 'daily_report':
                values = dict(EXAMPLES, source=dict(name='每日简报'))
            return render_template(text, indent=False, **values)
        role = {name: editor.toPlainText() for name, editor in self.role_editors.items()}
        default = 'group' if key.startswith(('daily_', 'group_')) or key in ('sender', 'wecom_followup', 'idle_request') else 'private'
        role['default'] = role.get(default, '')
        values = dict(EXAMPLES, role={**EXAMPLES['role'], **role})
        if key == BASE:
            values['bridge'] = dict(protocol=self.editors['protocol'].toPlainText().strip())
        if key == 'wecom_followup':
            values['message'] = {k: json.dumps(v, ensure_ascii=False) for k, v in EXAMPLES['message'].items()}
        return render_template(text, **values)
