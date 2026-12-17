"""Shared editor for Bridge prompts and default roles."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPlainTextEdit, QPushButton, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)

from .settings import ADDED_PROMPT_LABELS, AddedPrompts, Settings


ROLES = {
    'private_instructions': ('公司私聊 <DP>', 'iLink 和企微私聊的默认角色。来源的独立提示词可覆盖此角色。'),
    'instructions': ('群聊 <DPG>', '群聊和每日简报的默认角色。'),
    'general_instructions': ('通用助手 <GPT>', '用于非公司业务，在独立提示词中用 <GPT> 引用。'),
}
SCENES = {
    'protocol': ('Bridge 公共协议', '追加在角色之后，适用于默认角色、独立角色和每日简报。留空不追加。'),
    'welcome': ('首次问候', '新 iLink 扫码接入或私聊 /new 后交给模型的指令。留空使用默认问候。使用提示由程序另发。'),
    'personal_background': ('个人微信资料标题', '绑定的个人微信私聊资料随 iLink 请求提交。标题下的花括号与缩进由 Bridge 添加。'),
    'group_explicit': ('群聊明确请求', '群聊前缀请求和企微引用追问使用这段后缀。'),
    'idle_request': ('群聊静默巡检', '群聊空闲后，作为处理积累消息的请求。留空不会停止巡检。'),
    'group_background': ('群聊背景说明', '位于群聊背景记录前，适用于明确请求和静默巡检。'),
    'wecom_followup': ('企微引用追问', '位于企微管理群的引用原文和新要求之前。'),
    'attachments': ('附件说明', '有附件时附加。文件名、路径和图片由 Bridge 单独处理。'),
    'forward_record': ('合并转发记录', '转发记录较长时，提示模型读取随附的文本文件。'),
    'daily_request': ('每日简报生成', '生成简报时使用。消息范围和报告路径由 Bridge 填入。'),
    'daily_chat': ('简报对话后缀', '在简报会话中处理普通问答或引用追问时附加。'),
}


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
        self.popup.setStyleSheet('background:#153846;color:white;padding:7px 10px;border:none;')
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
    """Use only spare header space, without truncating a sentence."""

    def __init__(self, hint=''):
        super().__init__()
        self.setObjectName('hint')
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.set_usage(hint)

    def set_usage(self, hint):
        self.usage = hint.partition('\n')[0].partition('。')[0]
        self._fit()

    def _fit(self):
        self.setText(self.usage if self.fontMetrics().horizontalAdvance(self.usage) <= self.width() else '')

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class PromptBrowser(QWidget):
    def __init__(self, changed, *, roles=False):
        super().__init__()
        self.entries = ROLES if roles else SCENES
        self.defaults = Settings if roles else AddedPrompts
        name = '角色提示词' if roles else 'Bridge 附加提示词'
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(22)
        left = QVBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索名称或正文' if roles else '搜索名称或正文   Ctrl+K')
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName('搜索' + name)
        self.search.setFixedWidth(220)
        left.addWidget(self.search)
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
        self.usage = UsageLabel()
        header.addWidget(self.title)
        header.addWidget(self.help)
        header.addWidget(self.usage, 1)
        right.addLayout(header)
        self.stack = QStackedWidget()
        self.stack.setMinimumHeight(158)
        right.addWidget(self.stack, 1)
        self.editors = {}
        self.rows = {}
        self.saved = {}
        for key in (ROLES if roles else ADDED_PROMPT_LABELS):
            label, hint = self.entries[key]
            item = QListWidgetItem(label)
            item.setToolTip(hint)
            item.setData(Qt.UserRole, key)
            self.items.addItem(item)
            self.rows[key] = item
            editor = QPlainTextEdit()
            editor.setAccessibleName(label)
            editor.setObjectName('promptBody')
            editor.document().setDocumentMargin(8)
            self.editors[key] = editor
            if not roles:
                editor.setPlaceholderText('留空使用默认问候' if key == 'welcome' else '留空时省略这段文字')
            editor.textChanged.connect(changed)
            editor.textChanged.connect(self.update_editor)
            self.stack.addWidget(editor)
        self.empty = QLabel('没有匹配的提示词，请更换关键词。')
        self.empty.setAlignment(Qt.AlignCenter)
        self.stack.addWidget(self.empty)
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
        self.search.textChanged.connect(self.filter)
        self.items.setCurrentRow(0)
        self.filter()

    @property
    def key(self):
        item = self.items.currentItem()
        return item.data(Qt.UserRole) if item else None

    @property
    def editor(self):
        return self.stack.currentWidget()

    def filter(self):
        query = self.search.text().strip().casefold()
        found = []
        for i, (key, item) in enumerate(self.rows.items()):
            text = ' '.join((key, item.text(), ADDED_PROMPT_LABELS.get(key, ''), self.editors[key].toPlainText()))
            match = query in text.casefold()
            item.setHidden(not match)
            if match:
                found.append(i)
        if self.items.currentRow() not in found:
            self.items.setCurrentRow(found[0] if found else -1)
        self.total.setText(f'匹配 {len(found)} 项' if query else f'{len(self.editors)} 项可编辑')

    def select(self, index):
        key = self.key
        self.stack.setCurrentWidget(self.editors.get(key, self.empty))
        self.title.setText(self.entries[key][0] if key else '搜索结果')
        self.usage.set_usage(self.entries[key][1] if key else '')
        for widget in (self.help, self.restore, self.reset):
            widget.setVisible(bool(key))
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
        self.detail.setText(f'{len(text)} 字    ' + ('未保存' if changed else '已保存'))
        hint = self.entries[key][1]
        if self.defaults is AddedPrompts:
            hint += '\n可引用 <DP>、<DPG> 或 <GPT>。'
        if key == 'personal_background':
            heading = text + ': ' if text else ''
            hint += '\n\n保存这两张图片。\n\n' + heading + '{\n    [2 张图片]\n}'
        self.help.setToolTip(hint + '\n保存并重启后生效。')
