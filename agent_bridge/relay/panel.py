"""Qt management panel for the WeChat, WeCom and iLink relay."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import secrets
import sys

from PySide6.QtCore import QLockFile, QSignalBlocker, QProcess, QProcessEnvironment, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QFormLayout, QHBoxLayout,
    QCheckBox, QDialog, QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
    QMenu, QSystemTrayIcon, QFrame, QSizePolicy, QAbstractItemView)

from .panel_control import PanelControl, python_executable, save_environment, user_environment
from .panel_avatars import load_avatars
from .panel_models import list_models
from .panel_prompts import PromptBrowser, UsageLabel, help_icon
from .panel_window import PanelWindow
from .panel_style import STYLE, ICONS, nav_icon, source_icon
from .settings import Settings, AddedPrompts, BotSettings
from .log_view import log_text, recent_activity


class RelayPanel(PanelWindow):
    def __init__(self, config):
        super().__init__()
        self.control = PanelControl(config)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.assets = ThreadPoolExecutor(max_workers=2)
        self.model_future = self.avatar_future = None
        self.models = None
        self.avatars = None
        self.future = None
        self.status_future = None
        self.callback = None
        self.dirty = False
        self.prompt_changed = False
        self.loading = True
        self.probe = None
        self.running = False
        self.tray = None
        self.quitting = False
        self.activate_path = Path(str(self.control.config) + '.panel.activate')
        self.setWindowTitle('DX 助理 · Agent Bridge 管理面板')
        self.resize(1150, 782)
        self.setMinimumSize(940, 650)
        root = QWidget()
        self.setCentralWidget(root)
        shell = QHBoxLayout(root)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName('sidebar')
        sidebar.setFixedWidth(200)
        shell.addWidget(sidebar)
        canvas = QWidget()
        canvas.setObjectName('canvas')
        shell.addWidget(canvas, 1)
        self.watch_frame(sidebar, canvas)
        layout = QVBoxLayout(canvas)
        layout.setContentsMargins(22, 17, 22, 8)
        layout.setSpacing(7)
        self.tabs = QTabWidget()
        self.tabs.setObjectName('pages')
        layout.addWidget(self.tabs, 1)
        self.build_overview()
        self.build_channels()
        self.build_sources()
        self.build_added_prompts()
        self.build_agent()
        self.build_daily()
        self.build_logs()
        self.tabs.tabBar().hide()
        self.build_sidebar(sidebar)
        self.prompt_shortcut = QShortcut(QKeySequence('Ctrl+K'), self)
        self.prompt_shortcut.activated.connect(self.show_prompts)
        footer = QHBoxLayout()
        self.save_state = QLabel('已保存')
        footer.addWidget(self.save_state)
        self.notice = self.hint(self.control.config.name)
        self.notice.setObjectName('notice')
        self.notice.setToolTip(str(self.control.config))
        self.notice.setTextFormat(Qt.PlainText)
        self.notice.setTextInteractionFlags(Qt.TextSelectableByMouse)
        footer.addWidget(self.notice, 1)
        self.reload_button = self.button('重新加载', self.reload_config)
        self.reload_button.setToolTip('从磁盘重新读取配置，不重启 Bridge')
        footer.addWidget(self.reload_button)
        self.save_button = self.button('保存配置', self.save)
        self.restart_button = self.button('保存并重启', self.restart); self.restart_button.setObjectName('primary')
        footer.addWidget(self.save_button); footer.addWidget(self.restart_button); layout.addLayout(footer)
        self.save_shortcut = QShortcut(QKeySequence.Save, self); self.save_shortcut.activated.connect(self.save)
        self.save_button.setToolTip('Ctrl+S · 新增来源、名称和出口可直接保存生效。提示词和模型请使用“保存并重启”。')
        self.restart_button.setToolTip('保存全部设置并重新启动服务')
        self.setStyleSheet(STYLE)
        self.populate(self.control.read())
        self.timer = QTimer(self); self.timer.setInterval(500); self.timer.timeout.connect(self.poll); self.timer.start()
        self.ticks = 0
        self.refresh()

    def build_sidebar(self, sidebar):
        nav = QVBoxLayout(sidebar)
        nav.setContentsMargins(12, 22, 12, 8)
        nav.setSpacing(4)
        brand = QHBoxLayout()
        brand.setContentsMargins(10, 0, 0, 6)
        logo = QLabel('DX')
        logo.setObjectName('monogram')
        logo.setFixedSize(40, 40)
        logo.setAlignment(Qt.AlignCenter)
        logo.setAttribute(Qt.WA_TransparentForMouseEvents)
        brand.addWidget(logo)
        text = QVBoxLayout()
        text.setSpacing(0)
        for label, style in (('DX 助理', 'brand'), ('Agent Bridge', 'brandTag')):
            item = QLabel(label)
            item.setObjectName(style)
            item.setAttribute(Qt.WA_TransparentForMouseEvents)
            text.addWidget(item)
        brand.addSpacing(6)
        brand.addLayout(text, 1)
        nav.addLayout(brand)
        self.nav_buttons = {}
        groups = {'运行概览': '消息接入', 'Bridge 附加提示词': '提示词与模型', '每日简报': '日常运行'}
        for i in range(self.tabs.count()):
            title = self.tabs.tabText(i)
            if title in groups:
                nav.addSpacing(17)
                group = QLabel(groups[title])
                group.setObjectName('navSection')
                nav.addWidget(group)
            button = QPushButton(nav_icon(ICONS[title]), '  ' + title)
            button.setIconSize(QSize(18, 18))
            button.setAccessibleName(title)
            button.setObjectName('nav')
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.clicked.connect(lambda checked=False, index=i: self.tabs.setCurrentIndex(index))
            self.nav_buttons[title] = button
            nav.addWidget(button)
        nav.addStretch()
        self.badge = QLabel('正在读取状态')
        self.badge.setObjectName('badge')
        self.badge.setWordWrap(True)
        self.badge.setAlignment(Qt.AlignCenter)
        nav.addWidget(self.badge)
        jump = QPushButton('搜索提示词     Ctrl+K')
        jump.setObjectName('nav')
        jump.clicked.connect(self.show_prompts)
        nav.addWidget(jump)
        nav.addLayout(self.window_buttons())
        self.tabs.currentChanged.connect(self.page_changed)
        self.page_changed(0)

    def page_changed(self, index):
        title = self.tabs.tabText(index)
        self.nav_buttons[title].setChecked(True)
        if title == '模型与角色' and self.models is None:
            self.refresh_models()
        if title == '来源与会话' and self.avatars is None:
            self.refresh_avatars()

    def show_prompts(self):
        self.tabs.setCurrentIndex(self.prompt_index)
        self.prompts.search.setFocus()
        self.prompts.search.selectAll()

    def button(self, text, action):
        button = QPushButton(text); button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed); button.clicked.connect(action); return button

    def page(self, title):
        body = QWidget(); body.setObjectName('pageBody')
        box = QVBoxLayout(body); box.setContentsMargins(16, 14, 16, 14); box.setSpacing(11)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setWidget(body)
        self.tabs.addTab(scroll, title)
        return box

    @staticmethod
    def hint(text):
        label = QLabel(text); label.setWordWrap(True); label.setObjectName('hint'); return label

    def section(self, box, title, description='', *, tooltip=''):
        row = QHBoxLayout()
        label = QLabel(title)
        label.setObjectName('heading')
        row.addWidget(label)
        if description:
            if tooltip or '\n' in description:
                row.addWidget(help_icon(tooltip or description))
            row.addWidget(self.hint(description) if tooltip else UsageLabel(description), 1)
        else:
            row.addStretch()
        box.addLayout(row)
        return row

    @staticmethod
    def form():
        form = QFormLayout(); form.setHorizontalSpacing(22); form.setVerticalSpacing(12)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        return form

    def field(self, form, label, default=''):
        edit = QLineEdit(default); form.addRow(label, edit); edit.textChanged.connect(self.changed); return edit

    def action_field(self, form, label, action, button_text='浏览…'):
        edit = QLineEdit(); edit.textChanged.connect(self.changed)
        row = QHBoxLayout(); row.setContentsMargins(0, 0, 0, 0); row.setSpacing(8)
        row.addWidget(edit, 1)
        button = self.button(button_text, action); button.setFixedWidth(80); button.setToolTip(label + ' · ' + button_text)
        row.addWidget(button); form.addRow(label, row)
        edit.setMinimumHeight(34); button.setFixedHeight(34)
        return edit

    def changed(self, *args):
        if not self.loading:
            try:
                form = self.form_data()
                self.dirty = form != self.saved_form
                self.prompt_changed = any(form[k] != self.saved_form[k] for k in ('backend', 'model', 'opencode_model', 'added_prompts', *self.roles.editors))
            except ValueError:
                self.dirty = True
            self.filter_sources()
            self.update_buttons()

    def build_overview(self):
        box = self.page('运行概览')
        cards = QHBoxLayout(); cards.setSpacing(12)
        for attr, caption in (('service_metric', '服务状态'), ('source_metric', '已保存来源'), ('session_metric', '已绑定会话')):
            card = QWidget(); card.setObjectName('card'); content = QVBoxLayout(card)
            content.setContentsMargins(16, 12, 16, 12); content.addWidget(self.hint(caption))
            value = QLabel('—'); value.setObjectName('metric'); value.setWordWrap(True); content.addWidget(value)
            setattr(self, attr, value); cards.addWidget(card, 1)
        box.addLayout(cards)
        row = QHBoxLayout()
        self.start_button = self.button('启动服务', self.start); self.start_button.setObjectName('primary')
        self.stop_button = self.button('停止服务', self.stop)
        row.addWidget(self.start_button); row.addWidget(self.stop_button)
        row.addWidget(self.button('检查已保存配置', self.check))
        row.addStretch()
        self.prompt_button = self.button('Bridge 附加提示词', self.show_prompts)
        row.addWidget(self.prompt_button)
        box.addLayout(row)
        self.section(box, '最近活动')
        self.activity = QPlainTextEdit(); self.activity.setReadOnly(True); self.activity.setMinimumHeight(100); self.activity.setMaximumHeight(180)
        self.activity.setPlaceholderText('收到请求后，这里显示处理进度与发送结果。'); box.addWidget(self.activity, 1)
        paths = QHBoxLayout()
        heading = QLabel('工作目录')
        heading.setObjectName('heading')
        paths.addWidget(heading)
        paths.addStretch()
        cache = self.button('打开附件缓存', lambda: self.open_path(self.control.settings().state_dir / 'media'))
        cache.setObjectName('link')
        paths.addWidget(cache)
        box.addLayout(paths)
        form = self.form()
        self.workdir = self.action_field(form, '工作目录', self.choose_workdir)
        self.state_dir = self.action_field(form, '数据目录', lambda: self.open_path(self.state_dir.text()), '打开')
        box.addLayout(form)
        box.addWidget(self.hint('关闭面板后服务继续运行。停止或重启会清空待处理的内存消息，请在空闲时操作。'))

    def build_sources(self):
        box = self.page('来源与会话')
        self.section(box, '接入来源', '双击单元格编辑，右键复制 ID。灰色的消息出口 ID 和会话 ID 由服务自动提供。\n'
                     '消息入口 ID 标识消息来源。消息出口 ID 留空使用默认路由，个人微信私聊可填 iLink，群聊可填企微。\n'
                     '独立提示词留空使用默认角色，支持 <DP>、<DPG> 和 <GPT>。')
        toolbar = QHBoxLayout()
        self.source_search = QLineEdit()
        self.source_search.setClearButtonEnabled(True); self.source_search.textChanged.connect(self.filter_sources)
        toolbar.addWidget(self.source_search, 1)
        self.source_count = self.hint(''); toolbar.addWidget(self.source_count)
        toolbar.addWidget(self.button('新增来源', lambda: self.add_source({})))
        toolbar.addWidget(self.button('渠道接入', lambda: self.nav_buttons['渠道接入'].click()))
        box.addLayout(toolbar)
        self.sources = QTableWidget(0, 5)
        self.sources.setHorizontalHeaderLabels(['消息入口 ID', '显示名称', '消息出口 ID', '会话 ID', '独立提示词'])
        self.sources.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.sources.horizontalHeader().setStretchLastSection(True)
        self.sources.horizontalHeader().moveSection(1, 0)
        self.sources.setIconSize(QSize(30, 30))
        self.sources.setColumnWidth(0, 164); self.sources.setColumnWidth(1, 162); self.sources.setColumnWidth(2, 165)
        self.sources.setColumnWidth(3, 185); self.sources.setMinimumHeight(240)
        self.sources.setAlternatingRowColors(True); self.sources.setWordWrap(False)
        self.sources.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sources.setSelectionMode(QAbstractItemView.SingleSelection)
        self.sources.setContextMenuPolicy(Qt.CustomContextMenu)
        self.sources.customContextMenuRequested.connect(self.source_menu)
        self.sources.verticalHeader().setDefaultSectionSize(44); self.sources.verticalHeader().setVisible(False)
        self.sources.setShowGrid(False)
        self.sources.itemSelectionChanged.connect(self.update_buttons)
        self.sources.itemChanged.connect(self.source_changed)
        box.addWidget(self.sources, 1)
        row = QHBoxLayout()
        self.source_prompt_button = self.button('编辑提示词', self.edit_source_instructions)
        self.source_preview = self.button('预览提示词', self.preview_role)
        self.remove_source_button = self.button('移除来源', self.remove_source)
        self.move_up_button = self.button('上移', lambda: self.move_source(-1))
        self.move_down_button = self.button('下移', lambda: self.move_source(1))
        for button in (self.source_prompt_button, self.source_preview, self.remove_source_button,
                       self.move_up_button, self.move_down_button):
            row.addWidget(button)
        self.session_button = QPushButton('会话操作'); menu = QMenu(self.session_button)
        self.session_actions = []
        for label, action in (('重置会话', self.reset_session), ('检查会话占用', lambda: self.session_access(False)), ('解除会话占用', lambda: self.session_access(True))):
            item = menu.addAction(label); item.triggered.connect(action); self.session_actions.append(item)
        self.session_button.setMenu(menu); row.addWidget(self.session_button)
        row.addStretch(); box.addLayout(row)
        form = self.form()
        self.accounts_file = self.action_field(form, '公司账号映射 YAML', self.edit_accounts, '编辑…')
        box.addLayout(form)

    def set_session_backend(self):
        self.session_engine = 'OpenCode' if self.raw.get('backend') == 'opencode' else 'Codex'
        label = self.session_engine + ' 会话 ID'
        self.sources.horizontalHeaderItem(3).setText(label)
        self.source_search.setPlaceholderText('搜索名称、消息入口 ID、消息出口 ID 或 ' + label)
        self.session_actions[0].setText('重置 ' + self.session_engine + ' 会话')
        for action in self.session_actions[1:]:
            action.setVisible(self.session_engine == 'Codex')
        self.session_button.setToolTip('停止服务并保存配置后，可重置会话' +
                                       ('或检查占用' if self.session_engine == 'Codex' else ''))
        with QSignalBlocker(self.sources):
            for row in range(self.sources.rowCount()):
                self.set_session_cell(row, '')

    def set_session_cell(self, row, value):
        item = self.sources.item(row, 3)
        item.setText(value)
        item.setToolTip(value)
        item.setData(Qt.UserRole, value)
        item.setData(Qt.UserRole + 1, value)

    def refresh_avatars(self):
        if self.avatar_future is None:
            self.avatar_future = self.assets.submit(load_avatars, self.control.settings().state_dir, self.raw.get('sources', []))

    def set_avatar(self, row):
        user = self.sources.item(row, 0).text().strip()
        label = self.sources.item(row, 1)
        with QSignalBlocker(self.sources):
            label.setIcon(source_icon(label.text(), (self.avatars or {}).get(user)))

    def set_prompt_editable(self, row):
        prompt = self.sources.item(row, 4)
        personal = self.sources.item(row, 0).text().strip().startswith('wxid_')
        with QSignalBlocker(self.sources):
            flags = prompt.flags()
            prompt.setFlags(flags & ~Qt.ItemIsEditable if personal else flags | Qt.ItemIsEditable)

    def source_changed(self, item):
        if not self.loading and item.column() == 0:
            self.set_prompt_editable(item.row())
        if not self.loading and item.column() in (0, 1):
            self.set_avatar(item.row())
        self.changed()

    def filter_sources(self, *_):
        query = self.source_search.text().strip().casefold()
        visible = 0
        for row in range(self.sources.rowCount()):
            match = not query or any(query in self.sources.item(row, col).text().casefold() for col in range(5))
            self.sources.setRowHidden(row, not match); visible += match
        total = self.sources.rowCount()
        self.source_count.setText(f'{visible} / {total} 个来源' if query else f'{total} 个来源')
        count = sum(self.sources.item(i, 0).text().startswith('ilink:') for i in range(total))
        self.ilink_count.setText(f'{count} 个来源')
        self.update_buttons()

    def login_ilink(self):
        if self.probe is not None or self.future is not None: return
        if self.state_dir.text().strip() != self.control.read().get('state_dir', 'relay-data'):
            self.notice.setText('请先保存数据目录修改，再接入 iLink。'); return
        self.ilink_dialog = QDialog(self)
        self.ilink_dialog.setWindowTitle('接入 iLink 微信')
        self.ilink_dialog.setModal(True)
        box = QVBoxLayout(self.ilink_dialog)
        self.ilink_note = QLabel('正在获取二维码。请用要接入的微信扫码，成功后会加入来源列表。')
        self.ilink_note.setWordWrap(True); box.addWidget(self.ilink_note)
        self.ilink_qr = QLabel(); self.ilink_qr.setAlignment(Qt.AlignCenter); box.addWidget(self.ilink_qr)
        self.ilink_cancel = self.button('关闭', self.ilink_dialog.reject); box.addWidget(self.ilink_cancel)
        self.ilink_dialog.finished.connect(lambda _: self.cancel_binding())
        self.ilink_dialog.resize(380, 400)
        self.ilink_output = ''
        self.ilink_peer = None
        self.ilink_account = None
        self.probe = QProcess(self); self.probe.setWorkingDirectory(str(self.control.root))
        env = QProcessEnvironment.systemEnvironment(); env.insert('PYTHONIOENCODING', 'utf-8')
        self.probe.setProcessEnvironment(env)
        self.probe.readyReadStandardOutput.connect(self.ilink_login_output)
        self.probe.finished.connect(self.ilink_login_finished)
        self.probe.errorOccurred.connect(lambda _: self.ilink_note.setText('登录进程异常，请关闭后重试。'))
        root = self.control.settings().state_dir / 'ilink'
        self.probe.start(python_executable(), ['-u', '-m', 'agent_bridge.relay.ilink', '--root', str(root)])
        self.update_buttons(); self.ilink_dialog.show()

    def ilink_login_output(self):
        self.ilink_output += bytes(self.probe.readAllStandardOutput()).decode('utf-8', errors='replace')
        while '\n' in self.ilink_output:
            line, self.ilink_output = self.ilink_output.split('\n', 1)
            try: value = json.loads(line)
            except ValueError: continue
            if value.get('qr_path'):
                self.ilink_qr.setPixmap(QPixmap(value['qr_path']).scaled(280, 280, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                self.ilink_note.setText('请用手机微信扫码并确认登录。')
            if value.get('peer'): self.ilink_peer = value['peer']
            if value.get('account'): self.ilink_account = value['account']

    def accept_ilink_login(self, account, peer):
        from .ilink import conversation_id
        user = conversation_id(account, peer)
        for row in range(self.sources.rowCount()):
            if self.sources.item(row, 0).text() == user:
                self.sources.item(row, 0).setData(Qt.UserRole, account)
                self.sources.selectRow(row)
                return
        count = sum(self.sources.item(r, 0).text().startswith('ilink:') for r in range(self.sources.rowCount()))
        self.add_source(dict(conversation=user, ilink_account=account,
                             label='iLink 微信' if not count else f'iLink 微信 {count + 1}'))

    def ilink_login_finished(self, code, status):
        self.ilink_login_output()
        process = self.probe; self.probe = None
        self.ilink_qr.clear()
        if code == 0 and self.ilink_peer and self.ilink_account:
            self.accept_ilink_login(self.ilink_account, self.ilink_peer)
            self.ilink_dialog.accept()
            self.nav_buttons['来源与会话'].click()
            self.notice.setText('iLink 登录已保存。点击“保存配置”后，新账号首次接入会自动发送使用提示和问候。已有服务重新登录后需保存并重启。')
        else: self.ilink_note.setText('登录未完成或二维码已过期，请关闭后重试。')
        process.deleteLater(); self.update_buttons()

    def build_channels(self):
        box = self.page('渠道接入')
        row = self.section(box, 'iLink', '扫码接入微信私聊，保存配置后生效。\n原账号重新登录后，请保存并重启。')
        self.ilink_count = self.hint('')
        row.addWidget(self.ilink_count)
        self.ilink_login = self.button('接入 iLink', self.login_ilink)
        self.ilink_login.setObjectName('primary')
        row.addWidget(self.ilink_login)

        self.divider(box)
        row = self.section(box, '个人微信 Bot', '个人微信小号，需要小号在本机微信常驻。能接受微信转发和接入群聊。',
                           tooltip='只读模式下不会通过个人微信发送消息。\n可设置其他消息出口，私聊使用 iLink，群聊使用企微。')
        row.addWidget(self.button('查找微信会话', self.search_contacts))
        form = self.form()
        self.account = self.action_field(form, '微信账号目录', self.choose_account)
        mode = QHBoxLayout()
        mode.setSpacing(10)
        self.wechat_mode = QComboBox()
        self.wechat_mode.setAccessibleName('个人微信接入模式')
        self.wechat_mode.addItem('只读', False)
        self.wechat_mode.setFixedWidth(125)
        mode.addWidget(self.wechat_mode)
        mode.addSpacing(10)
        mode.addWidget(QLabel('群聊触发前缀'))
        self.group_prefix = QLineEdit('/ai')
        self.group_prefix.setAccessibleName('群聊触发前缀')
        self.group_prefix.setToolTip('群聊静默 3 分钟后处理，使用触发前缀可立即处理。')
        self.group_prefix.setFixedWidth(100)
        self.group_prefix.textChanged.connect(self.changed)
        mode.addWidget(self.group_prefix)
        mode.addStretch()
        form.addRow('接入模式', mode)
        form.itemAt(0, QFormLayout.LabelRole).widget().setMinimumWidth(95)
        self.discover_groups = QCheckBox('发现新个人微信群时通知企微管理群')
        self.discover_groups.stateChanged.connect(self.changed)
        form.addRow('', self.discover_groups)
        box.addLayout(form)

        self.divider(box)
        row = self.section(box, '企业微信 Bot', '企微私聊自动接入，管理群接收群聊回复和每日简报。\n'
                           '引用来源回复并 @机器人可追问，其他 @请求进入已启用的每日简报对话。\n'
                           '绑定群聊前请保存凭据并停止服务。')
        self.bind_button = self.button('识别并绑定群聊', self.bind_group)
        self.cancel_bind = self.button('取消绑定', self.cancel_binding)
        self.cancel_bind.setEnabled(False)
        row.addWidget(self.bind_button)
        row.addWidget(self.cancel_bind)
        self.binding_note = self.hint('')
        self.binding_note.hide()
        self.binding_note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.binding_note)
        form = self.form()
        self.chat_id = self.field(form, '企微管理群 ID')
        form.labelForField(self.chat_id).setMinimumWidth(95)
        self.chat_id.setPlaceholderText('填写已绑定的群 ID，或点击识别并绑定群聊')
        self.bot_value = QLineEdit()
        self.secret_value = QLineEdit()
        for label, editor in (('设置 Bot ID', self.bot_value), ('设置 Secret', self.secret_value)):
            editor.setEchoMode(QLineEdit.Password)
            editor.setPlaceholderText('留空保留已有值')
            form.addRow(label, editor)
        box.addLayout(form)
        row = QHBoxLayout()
        self.credentials_status = self.hint('')
        self.credentials_status.setWordWrap(False)
        row.addWidget(self.credentials_status)
        row.addSpacing(12)
        row.addWidget(UsageLabel('保存凭据后请重启服务。'), 1)
        self.credentials_button = self.button('保存企微凭据', self.save_credentials)
        row.addWidget(self.credentials_button)
        box.addLayout(row)
        box.addStretch()

    @staticmethod
    def divider(box):
        line = QFrame()
        line.setObjectName('divider')
        line.setFixedHeight(1)
        box.addWidget(line)

    def build_agent(self):
        box = self.page('模型与角色')
        row = self.section(box, '模型', '切换后请保存并重启。\n模型列表来自所选后端的本机 CLI。两个后端分别保留模型选择。')
        self.backend = QComboBox()
        self.backend.setAccessibleName('执行后端')
        self.backend.addItem('Codex', 'codex')
        self.backend.addItem('OpenCode', 'opencode')
        self.backend.currentIndexChanged.connect(self.backend_changed)
        row.insertWidget(2, self.backend)
        self.model = QComboBox()
        self.model.setMinimumWidth(185)
        self.model.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.model.currentIndexChanged.connect(self.model_changed)
        row.insertWidget(3, self.model, 2)
        self.model_refresh = self.button('刷新列表', self.refresh_models)
        row.addWidget(self.model_refresh)
        row.addWidget(self.button('附加提示词', self.show_prompts))
        self.roles = PromptBrowser(self.changed, roles=True)
        for key, editor in self.roles.editors.items():
            setattr(self, key, editor)
        box.addWidget(self.roles, 1)
        self.permissions = self.hint('')
        box.addWidget(self.permissions)

    def backend_changed(self):
        if self.model_future is not None:
            self.model_future.cancel()
            self.model_future = None
        self.models = None
        self.model_refresh.setEnabled(True)
        self.model_refresh.setText('刷新列表')
        self.set_model(self.model_choices[self.backend.currentData()])
        if self.nav_buttons['模型与角色'].isChecked():
            self.refresh_models()
        self.changed()

    def model_changed(self):
        self.model_choices[self.backend.currentData()] = self.model.currentData() or None
        self.model.setToolTip(self.model.currentText())
        self.changed()

    def refresh_models(self):
        if self.model_future is None:
            self.model_refresh.setEnabled(False)
            self.model_refresh.setText('读取中…')
            backend = self.backend.currentData()
            directory = self.control.config.parent / self.workdir.text().strip()
            self.model_future = self.assets.submit(lambda: list_models(backend, directory))

    def set_model(self, selected):
        self.model.setAccessibleName(self.backend.currentText() + ' 模型')
        hint = ('OpenCode 使用本机配置的模型和工具权限。' if self.backend.currentData() == 'opencode'
                else 'Codex 使用完全访问权限，执行操作无需审批。')
        self.permissions.setText(hint + '切换后端并保存时会重置所有会话。')
        with QSignalBlocker(self.model):
            self.model.clear()
            self.model.addItem('跟随 CLI 默认', '')
            for model in self.models or ():
                self.model.addItem(model, model)
            if selected and self.model.findData(selected) < 0:
                self.model.addItem(selected + '（当前配置）', selected)
            self.model.setCurrentIndex(self.model.findData(selected or ''))
            self.model.setToolTip(self.model.currentText())

    def build_added_prompts(self):
        self.prompt_index = self.tabs.count()
        box = self.page('Bridge 附加提示词')
        self.prompts = PromptBrowser(self.changed)
        self.added_editors = self.prompts.editors
        box.addWidget(self.prompts, 1)

    def build_logs(self):
        box = self.page('运行日志')
        self.section(box, '运行日志', '显示最近约 40 KB，每 2 秒自动更新。\n暂停期间仍可手动刷新和切换文件。')
        self.log_kind = QComboBox(); self.log_kind.addItems(['relay.log', 'relay.stderr.log', 'relay.stdout.log'])
        self.log_kind.currentIndexChanged.connect(self.refresh_logs)
        row = QHBoxLayout(); row.addWidget(self.log_kind); row.addWidget(self.button('刷新', self.refresh_logs))
        row.addWidget(self.button('打开日志文件', lambda: self.open_path(self.control.settings().state_dir / self.log_kind.currentText())))
        row.addStretch(); box.addLayout(row)
        filters = QHBoxLayout()
        self.log_search = QLineEdit(); self.log_search.setPlaceholderText('搜索来源、任务 ID 或错误信息')
        self.log_search.setClearButtonEnabled(True)
        self.log_errors = QCheckBox('仅看异常'); self.log_raw = QCheckBox('原始日志')
        self.log_pause = QCheckBox('暂停刷新')
        for widget in (self.log_search, self.log_errors, self.log_raw, self.log_pause): filters.addWidget(widget)
        box.addLayout(filters)
        self.log_search.textChanged.connect(self.render_logs)
        self.log_errors.toggled.connect(self.render_logs); self.log_raw.toggled.connect(self.render_logs)
        self.log_pause.toggled.connect(self.toggle_log_pause)
        self.log_refresh_requested = False
        self.log_view_text = ''
        self.logs = QPlainTextEdit(); self.logs.setReadOnly(True); box.addWidget(self.logs, 1)

    def refresh_logs(self, *_):
        self.log_refresh_requested = True
        # Do not leave the previous file's text under a newly selected filename.
        if getattr(self, 'displayed_log_kind', None) != self.log_kind.currentText():
            self.log_view_text = ''; self.logs.setPlainText('正在读取日志…')
        self.refresh()

    def toggle_log_pause(self, paused):
        self.render_logs()
        if not paused: self.refresh_logs()

    def build_daily(self):
        box = self.page('每日简报')
        self.section(box, '每日简报', '用独立对话汇总各来源消息，结果发至企微管理群。')
        self.daily_enabled = QCheckBox('启用每日简报')
        self.daily_enabled.toggled.connect(self.changed); box.addWidget(self.daily_enabled)
        self.daily_status = QLabel(); self.daily_status.setWordWrap(True)
        self.daily_status.setTextInteractionFlags(Qt.TextSelectableByMouse); box.addWidget(self.daily_status)
        row = QHBoxLayout()
        self.daily_button = self.button('立即生成简报', self.generate_briefing); self.daily_button.setObjectName('primary'); row.addWidget(self.daily_button)
        self.latest_report = None
        self.report_button = self.button('打开最近简报', lambda: self.open_path(self.latest_report))
        self.report_button.setEnabled(False); row.addWidget(self.report_button)
        row.addWidget(self.button('打开简报目录', lambda: self.open_path(self.control.settings().state_dir / 'briefings')))
        row.addStretch(); box.addLayout(row)
        self.daily_settings = QWidget()
        settings_box = QVBoxLayout(self.daily_settings); settings_box.setContentsMargins(0, 0, 0, 0); settings_box.setSpacing(10)
        self.daily_enabled.toggled.connect(self.daily_settings.setEnabled)
        self.daily_settings.setEnabled(self.daily_enabled.isChecked())
        self.section(settings_box, '生成计划', '服务运行时到点生成，忙碌时延后。\n报告保存成功后清除已纳入的待总结消息，生成期间的新消息留待下次。')
        form = self.form()
        self.daily_time = self.field(form, '北京时间 HH:MM', '20:00')
        self.daily_time.setPlaceholderText('留空仅手动生成'); self.daily_time.setMaximumWidth(200)
        settings_box.addLayout(form)
        self.section(settings_box, '附加资料与要求', '自动纳入本 Bridge 的所有来源，可补充其他 Bridge 的消息档案。\n技能入口由角色提示词指定。')
        form = self.form()
        self.daily_histories = QPlainTextEdit(); self.daily_histories.setMinimumHeight(64); self.daily_histories.setMaximumHeight(100)
        self.daily_histories.setPlaceholderText('其他 bridge 的 messages.jsonl 路径，每行一个')
        self.daily_histories.textChanged.connect(self.changed); form.addRow('其他消息档案', self.daily_histories)
        self.daily_instructions = QPlainTextEdit(); self.daily_instructions.setFixedHeight(86)
        self.daily_instructions.setPlaceholderText('留空使用群聊默认；<DP> 公司私聊，<DPG> 群聊，<GPT> 通用助手')
        self.daily_instructions.textChanged.connect(self.changed)
        form.addRow('独立提示词', self.daily_instructions); settings_box.addLayout(form)
        box.addWidget(self.daily_settings)
        box.addStretch()

    def generate_briefing(self):
        if self.dirty:
            self.notice.setText('请先保存并重启，再生成简报。'); return
        self.task(self.control.request_briefing, lambda _: self.notice.setText('已请求生成；服务空闲后处理，结果显示在每日简报页。'))

    def populate(self, raw):
        self.loading = True
        self.raw = raw
        self.account.setText(raw.get('account', ''))
        self.workdir.setText(raw.get('working_directory', 'agent-workspace'))
        self.state_dir.setText(raw.get('state_dir', 'relay-data'))
        self.model_choices = {'codex': raw.get('model') or None, 'opencode': raw.get('opencode_model') or None}
        self.backend.setCurrentIndex(self.backend.findData(raw.get('backend', 'codex')))
        self.set_model(self.model_choices[self.backend.currentData()])
        legacy = next((s.get('prefix') for s in raw.get('sources', []) if s.get('conversation', '').endswith('@chatroom') and s.get('prefix')), '/ai')
        self.group_prefix.setText(raw.get('group_prefix', legacy))
        self.instructions.setPlainText(raw.get('instructions', Settings.instructions))
        self.private_instructions.setPlainText(raw.get('private_instructions', Settings.private_instructions))
        self.general_instructions.setPlainText(raw.get('general_instructions', Settings.general_instructions))
        added = raw.get('added_prompts', {})
        for name, editor in self.added_editors.items():
            editor.setPlainText(added.get(name, getattr(AddedPrompts, name)))
        self.accounts_file.setText(raw.get('accounts_file', ''))
        self.discover_groups.setChecked(raw.get('discover_groups', True))
        daily = raw.get('daily_briefing') or {}
        self.daily_enabled.setChecked(bool(daily))
        self.daily_instructions.setPlainText(daily.get('instructions', ''))
        self.daily_time.setText(daily.get('time', '20:00'))
        self.daily_histories.setPlainText('\n'.join(daily.get('additional_histories', [])))
        self.avatars = None
        if self.avatar_future is not None:
            self.avatar_future.cancel()
            self.avatar_future = None
        current = self.sources.item(self.sources.currentRow(), 0)
        selected_id = current.text() if current else None
        self.sources.setRowCount(0)
        self.set_session_backend()
        selected_row = 0
        for i, item in enumerate(raw.get('sources', [])):
            self.add_source(item)
            if item['conversation'] == selected_id:
                selected_row = i
        if self.sources.rowCount():
            self.sources.selectRow(selected_row)
        bot = raw.get('aibot', {})
        self.chat_id.setText(bot.get('chat_id', ''))
        self.bot_id_key = bot.get('bot_id_env', BotSettings.bot_id_env)
        self.bot_secret_key = bot.get('secret_env', BotSettings.secret_env)
        self.credential_status()
        self.saved_form = self.form_data()
        self.prompts.mark_saved(self.saved_form['added_prompts'])
        self.roles.mark_saved(self.saved_form)
        self.loading = False; self.dirty = self.prompt_changed = False
        self.filter_sources()
        if self.nav_buttons['来源与会话'].isChecked():
            self.refresh_avatars()

    def add_source(self, source):
        self.sources.blockSignals(True)
        row = self.sources.rowCount(); self.sources.insertRow(row)
        for col, name in enumerate(('conversation', 'label', 'reply_to', 'session_id', 'instructions')):
            item = QTableWidgetItem(source.get(name) or '')
            self.sources.setItem(row, col, item)
        outlet = self.sources.item(row, 2)
        outlet.setData(Qt.UserRole, source.get('reply_to', ''))
        outlet.setData(Qt.UserRole + 1, outlet.text())
        self.set_session_cell(row, source.get('session_id') or '')
        self.sources.item(row, 0).setData(Qt.UserRole, source.get('ilink_account', ''))
        self.set_avatar(row)
        self.set_prompt_editable(row)
        self.sources.blockSignals(False)
        if not self.loading:
            self.source_search.clear()
            self.sources.selectRow(row)
            self.changed()

    def source_menu(self, pos):
        item = self.sources.itemAt(pos)
        if item is None: return
        row = item.row(); menu = QMenu(self)
        for col in (0, 2, 3):
            label = '复制' + self.sources.horizontalHeaderItem(col).text()
            value = self.sources.item(row, col).text()
            action = menu.addAction(label); action.setEnabled(bool(value))
            action.triggered.connect(lambda checked=False, text=value: QApplication.clipboard().setText(text))
        menu.exec(self.sources.viewport().mapToGlobal(pos))

    def move_source(self, direction):
        row = self.sources.currentRow(); target = row + direction
        if row < 0 or not 0 <= target < self.sources.rowCount(): return
        self.sources.blockSignals(True)
        try:
            for col in range(self.sources.columnCount()):
                first = self.sources.takeItem(row, col); second = self.sources.takeItem(target, col)
                self.sources.setItem(row, col, second); self.sources.setItem(target, col, first)
            self.sources.selectRow(target)
        finally:
            self.sources.blockSignals(False)
        self.changed()

    def prompt_row(self):
        row = self.sources.currentRow()
        if row < 0 or not self.sources.item(row, 0).text().strip().startswith('wxid_'):
            return row
        target = self.sources.item(row, 2).text().strip()
        if not target.startswith('ilink:'):
            return -1
        return next((i for i in range(self.sources.rowCount())
                     if self.sources.item(i, 0).text().strip() == target), -1)

    def role_preview(self):
        """Resolve the selected route with unsaved role edits, without opening a session."""
        row = self.prompt_row()
        if row < 0:
            return '此私聊仅接收资料，尚未绑定 iLink 会话。'
        user = self.sources.item(row, 0).text().strip()
        settings = replace(self.control.settings(), instructions=self.instructions.toPlainText(),
                           private_instructions=self.private_instructions.toPlainText(),
                           general_instructions=self.general_instructions.toPlainText(),
                           added_prompts=AddedPrompts(**self.prompt_values()))
        return settings.prompt_for(user, self.sources.item(row, 4).text())

    def preview_role(self):
        if self.sources.currentRow() < 0:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('提示词预览 · ' + self.sources.item(self.sources.currentRow(), 1).text())
        dialog.resize(720, 545)
        layout = QVBoxLayout(dialog)
        content = QPlainTextEdit()
        content.setReadOnly(True)
        content.setPlainText(self.role_preview())
        layout.addWidget(content, 1)
        row = QHBoxLayout()
        row.addWidget(UsageLabel('会话身份与场景文字在运行时加入。'), 1)
        row.addWidget(self.button('关闭', dialog.accept))
        layout.addLayout(row)
        dialog.exec()

    def edit_source_instructions(self):
        row = self.prompt_row()
        if row < 0:
            self.notice.setText('此私聊仅接收资料，请先绑定 iLink 会话。')
            return
        title = '独立提示词 · ' + self.sources.item(row, 1).text()
        if row != self.sources.currentRow():
            title += '（绑定的 iLink）'
        value, ok = QInputDialog.getMultiLineText(self, title,
            '留空使用默认角色，可引用 <DP>、<DPG>、<GPT>。', self.sources.item(row, 4).text())
        if ok:
            self.sources.item(row, 4).setText(value)

    def remove_source(self):
        if self.sources.currentRow() >= 0:
            self.sources.removeRow(self.sources.currentRow()); self.changed()

    def prompt_values(self):
        return {name: editor.toPlainText() for name, editor in self.added_editors.items()}

    def form_data(self):
        raw = dict(self.raw)
        raw.pop("timeout", None)
        raw.update(personal_wechat_send=self.wechat_mode.currentData(), account=self.account.text().strip(),
            working_directory=self.workdir.text().strip(), state_dir=self.state_dir.text().strip(),
            group_prefix=self.group_prefix.text().strip(), backend=self.backend.currentData(),
            model=self.model_choices['codex'], opencode_model=self.model_choices['opencode'],
            instructions=self.instructions.toPlainText(),
            private_instructions=self.private_instructions.toPlainText(), general_instructions=self.general_instructions.toPlainText(), discover_groups=self.discover_groups.isChecked())
        if self.accounts_file.text().strip(): raw['accounts_file'] = self.accounts_file.text().strip()
        else: raw.pop('accounts_file', None)
        raw['added_prompts'] = self.prompt_values()
        raw['sources'] = []
        for row in range(self.sources.rowCount()):
            values = [self.sources.item(row, col).text().strip() for col in range(4)]
            if not any(values) and not self.sources.item(row, 4).text().strip():
                continue
            if not values[0] or not values[1]:
                raise ValueError(f'来源第 {row + 1} 行：请填写消息入口 ID 和显示名称。')
            source = dict(conversation=values[0], label=values[1])
            outlet = self.sources.item(row, 2)
            destination = outlet.data(Qt.UserRole) if outlet.text() == outlet.data(Qt.UserRole + 1) else values[2]
            if destination: source['reply_to'] = destination
            account = self.sources.item(row, 0).data(Qt.UserRole)
            if account: source['ilink_account'] = account
            if raw['backend'] == self.raw.get('backend', 'codex'):
                session = self.sources.item(row, 3)
                value = session.data(Qt.UserRole) if session.text() == session.data(Qt.UserRole + 1) else values[3]
                if value: source['session_id'] = value
            if self.sources.item(row, 4).text().strip(): source['instructions'] = self.sources.item(row, 4).text()
            raw['sources'].append(source)
        raw['aibot'] = dict(raw.get('aibot', {}), chat_id=self.chat_id.text().strip())
        if self.daily_enabled.isChecked():
            raw['daily_briefing'] = dict(time=self.daily_time.text().strip(),
                additional_histories=[line.strip() for line in self.daily_histories.toPlainText().splitlines() if line.strip()])
            if self.daily_instructions.toPlainText().strip():
                raw['daily_briefing']['instructions'] = self.daily_instructions.toPlainText()
        else:
            raw.pop('daily_briefing', None)
        return raw

    def task(self, fn, callback=None):
        if self.future is not None:
            self.notice.setText('当前操作尚未完成，请稍候。'); return
        self.callback = callback
        self.future = self.pool.submit(fn)
        self.update_buttons()

    def poll(self):
        if self.model_future is not None and self.model_future.done():
            future, self.model_future = self.model_future, None
            self.model_refresh.setEnabled(True)
            self.model_refresh.setText('刷新列表')
            try:
                self.models = future.result()
                self.set_model(self.model.currentData())
            except Exception as exc:
                self.notice.setText(f'无法读取 {self.backend.currentText()} CLI 模型列表，已保留当前选择。{exc}')
        if self.avatar_future is not None and self.avatar_future.done():
            future, self.avatar_future = self.avatar_future, None
            self.avatars = {} if future.exception() else future.result()
            for row in range(self.sources.rowCount()):
                self.set_avatar(row)
        if self.activate_path.exists():
            target = self.activate_path.read_text(encoding='utf-8').strip()
            self.activate_path.unlink(missing_ok=True)
            self.show_panel()
            if target == 'prompts':
                self.show_prompts()
        if self.status_future is not None and self.status_future.done():
            future = self.status_future
            self.status_future = None
            try:
                self.show_status(future.result())
            except Exception as exc:
                self.notice.setText(f'状态读取失败：{exc}')
        if self.future is not None and self.future.done():
            future, callback = self.future, self.callback
            self.future = self.callback = None
            try:
                result = future.result()
                if callback: callback(result)
            except Exception as exc:
                self.notice.setText(f'操作失败：{exc}')
            self.update_buttons()
        self.ticks += 1
        if (self.ticks % 4 == 0 or self.log_refresh_requested) and self.future is None: self.refresh()

    def update_buttons(self):
        free = self.future is None and self.probe is None
        self.ilink_login.setEnabled(free)
        self.start_button.setEnabled(free and not self.running)
        self.stop_button.setEnabled(free and self.running)
        self.reload_button.setEnabled(free)
        self.save_button.setEnabled(free)
        self.save_shortcut.setEnabled(free)
        self.restart_button.setEnabled(free)
        self.bind_button.setEnabled(free and not self.running)
        self.daily_button.setEnabled(free and self.running and self.daily_enabled.isChecked())
        state = '● 未保存修改' if self.dirty else '已保存'
        if self.dirty and self.running and self.prompt_changed:
            state += ' · 需保存并重启'
        self.save_state.setText(state)
        self.save_state.setStyleSheet('color:#9b6617;' if self.dirty else 'color:#687b8c;')
        row = self.sources.currentRow()
        selected = row >= 0 and not self.sources.isRowHidden(row) and bool(self.sources.selectedItems())
        self.source_prompt_button.setEnabled(selected)
        self.source_preview.setEnabled(selected)
        self.remove_source_button.setEnabled(selected)
        filtered = bool(self.source_search.text().strip())
        self.move_up_button.setEnabled(selected and not filtered and row > 0)
        self.move_down_button.setEnabled(selected and not filtered and row < self.sources.rowCount() - 1)
        for button in (self.move_up_button, self.move_down_button):
            button.setToolTip('清空搜索后调整来源顺序' if filtered else '调整来源顺序')
        self.session_button.setEnabled(selected and free and not self.running and not self.dirty)
        self.bind_button.setToolTip('停止服务后可识别并绑定群聊' if self.running else '通过群内测试码识别目标群')

    def refresh(self):
        if self.future is not None or self.status_future is not None: return
        kind = self.log_kind.currentText()
        forced = self.log_refresh_requested; self.log_refresh_requested = False
        def fetch():
            snapshot = self.control.snapshot(); snapshot.update(view=self.control.tail(kind), view_kind=kind, view_forced=forced); return snapshot
        # Read-only polling must not disable action buttons or reject a click.
        self.status_future = self.pool.submit(fetch)

    def show_status(self, snapshot):
        if not self.dirty and self.future is None:
            current = self.control.read()
            if current != self.raw: self.populate(current)
        if 'backend' in snapshot and snapshot['backend'] != self.raw.get('backend', 'codex'):
            return
        self.running = snapshot['running']; self.badge.setText(snapshot['state'])
        state = snapshot['state']
        color = 'error' if any(word in state for word in ('失败', '异常', '中断', '离线')) else 'stopped' if not self.running else 'starting' if any(word in state for word in ('启动', '连接', '等待')) else 'running'
        self.badge.setProperty('state', color)
        self.badge.style().unpolish(self.badge); self.badge.style().polish(self.badge)
        if self.tray is not None:
            self.tray.setToolTip('Agent Bridge · ' + snapshot['state'])
        self.service_metric.setText(state)
        self.source_metric.setText(str(len(self.raw.get('sources', []))))
        self.session_metric.setText(str(len(snapshot['bindings'])))
        self.set_log(self.activity, recent_activity(snapshot['log']), newest_first=True)
        kind = snapshot.get('view_kind', self.log_kind.currentText())
        if kind != self.log_kind.currentText():
            self.log_refresh_requested = True
        elif not self.log_pause.isChecked() or snapshot.get('view_forced', False):
            self.log_view_text = snapshot['view']
            self.displayed_log_kind = kind
            self.render_logs()
        daily = snapshot.get('briefing', {})
        self.daily_status.setText(f"状态：{daily.get('status', '尚未生成')}　｜　发送：{daily.get('delivery', '—')}\n"
            f"独立会话：{daily.get('session_id', '首次生成时创建')}\n"
            f"最近简报：{daily.get('report', '—')}")
        self.latest_report = daily.get('report')
        self.report_button.setEnabled(bool(self.latest_report))
        was = self.loading; self.loading = True
        for row in range(self.sources.rowCount()):
            user = self.sources.item(row, 0).text()
            item = self.sources.item(row, 3)
            if item.text() == item.data(Qt.UserRole + 1):
                value = item.data(Qt.UserRole) or snapshot['bindings'].get(user, '')
                item.setText(value); item.setData(Qt.UserRole + 1, value)
                item.setToolTip(value or '尚未创建；收到请求后自动创建')
            item.setForeground(QColor('#8795a2' if not item.data(Qt.UserRole) and item.text() == item.data(Qt.UserRole + 1) else '#243647'))
            outlet = self.sources.item(row, 2)
            if outlet.text() == outlet.data(Qt.UserRole + 1):
                default = user if user.startswith(('ilink:', 'wecom:')) else 'wecom:' + self.chat_id.text().strip() if user.endswith('@chatroom') else ''
                value = outlet.data(Qt.UserRole) or default
                outlet.setText(value); outlet.setData(Qt.UserRole + 1, value)
            outlet.setToolTip(outlet.text() or '尚未绑定 iLink，可粘贴对应 iLink 的消息入口 ID')
            outlet.setForeground(QColor('#8795a2' if not outlet.data(Qt.UserRole) and outlet.text() == outlet.data(Qt.UserRole + 1) else '#243647'))
            for col in (0, 1, 4):
                cell = self.sources.item(row, col)
                cell.setToolTip('使用绑定的 iLink 提示词' if col == 4 and user.startswith('wxid_') else cell.text())
        self.loading = was; self.filter_sources()

    def render_logs(self, *_):
        self.set_log(self.logs, log_text(self.log_view_text, self.log_search.text().strip(),
            self.log_errors.isChecked(), self.log_raw.isChecked()) or '暂无匹配日志')

    @staticmethod
    def set_log(widget, text, newest_first=False):
        if widget.toPlainText() == text: return
        bar = widget.verticalScrollBar(); bottom = bar.value() >= bar.maximum(); old = bar.value()
        widget.setPlainText(text); bar.setValue(old if newest_first else bar.maximum() if bottom else old)

    def reload_config(self):
        if self.dirty and QMessageBox.question(self, '重新加载配置', '放弃面板中未保存的修改并读取磁盘配置？',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.populate(self.control.read())
        self.notice.setText('已重新加载配置。')

    def saved(self, _=None):
        self.raw = self.control.read()
        if self.saved_form['backend'] != self.raw.get('backend', 'codex'):
            self.set_session_backend()
        if self.raw.get('sources') != self.saved_form['sources']:
            self.avatars = None
            if self.nav_buttons['来源与会话'].isChecked():
                self.refresh_avatars()
        self.saved_form = self.saving_form
        self.roles.mark_saved(self.saved_form)
        self.prompts.mark_saved(self.saved_form['added_prompts'])
        self.changed()
        if self.dirty:
            self.notice.setText('配置已保存，仍有后续修改尚未保存。')
        else:
            self.notice.setText('配置已保存，已请求重启服务。' if self.restarting else '配置已保存。')

    def save(self):
        self.save_config(restart=False)

    def restart(self):
        self.save_config(restart=True)

    def save_config(self, *, restart):
        if self.control.read() != self.raw:
            self.notice.setText('磁盘配置已更新。请先保留需要的修改，再点击“重新加载”。')
            return
        try:
            raw = self.form_data()
        except ValueError as exc:
            self.notice.setText(str(exc))
            return
        self.saving_form = raw
        self.restarting = restart
        action = self.control.save_restart if restart else self.control.save
        self.task(lambda: action(raw), self.saved)

    def start(self):
        if self.dirty:
            self.notice.setText('请先保存修改，或点击“保存并重启”。'); return
        self.task(self.control.start, lambda _: self.notice.setText('已请求启动，正在等待监听就绪。'))

    def stop(self):
        self.task(self.control.stop, lambda _: self.notice.setText('服务已停止。'))

    def check(self):
        self.task(lambda: self.control.validate(self.control.read(), credentials=True),
                  lambda _: self.notice.setText('已保存配置与凭据完整性检查通过；未连接微信、模型或发送消息。'))

    def session_access(self, release):
        row = self.sources.currentRow()
        if row < 0: return
        if self.running or self.dirty:
            self.notice.setText('请先停止服务并保存配置，再检查或解除占用；以免把正在工作的 bridge 当成外部占用。'); return
        user = self.sources.item(row, 0).text()
        self.task(lambda: self.control.session_access(user, release), self.notice.setText)

    def edit_accounts(self):
        from .accounts import Accounts
        path = self.control.settings().accounts_file
        if not path:
            self.notice.setText('请先填写公司账号映射 YAML 路径并保存。'); return
        original = path.read_text(encoding='utf-8') if path.exists() else 'people: []\n'
        value, ok = QInputDialog.getMultiLineText(self, '公司账号表', '姓名、wechat_id、wecom_userid。消息出口 ID 在来源列表设置。保存后重启可接入新增来源。', original)
        if not ok: return
        if path.exists() and path.read_text(encoding='utf-8') != original:
            self.notice.setText('账号表已被自主绑定更新，请重新打开后编辑。'); return
        candidate = path.with_suffix('.check.yaml')
        try:
            candidate.write_text(value, encoding='utf-8'); Accounts(candidate).read()
            candidate.replace(path)
            self.notice.setText('账号表已保存；现有来源的新路由立即生效，新增来源保存并重启后接入。')
        except Exception as exc:
            self.notice.setText(f'账号表未保存：{exc}')
        finally: candidate.unlink(missing_ok=True)

    def reset_session(self):
        row = self.sources.currentRow()
        if row < 0: return
        if self.running or self.dirty:
            self.notice.setText('请先停止服务并保存配置，再重置选中会话。'); return
        user = self.sources.item(row, 0).text()
        if QMessageBox.question(self, '重置会话绑定', f'解除所选来源的 {self.session_engine} 绑定？旧对话将归档，下次请求创建新对话。') != QMessageBox.Yes: return
        self.task(lambda: self.control.reset_session(user), lambda _: (self.populate(self.control.read()), self.notice.setText('旧对话已归档；启动服务后下一次请求将创建新会话。')))

    def choose_account(self):
        path = QFileDialog.getExistingDirectory(self, '选择包含 db_storage 的微信账号目录')
        if path:
            if not (Path(path) / 'db_storage').is_dir():
                self.notice.setText('所选目录不包含 db_storage，请选择账号目录。'); return
            self.account.setText(Path(path).name)

    def choose_workdir(self):
        path = QFileDialog.getExistingDirectory(self, '选择工作目录')
        if path: self.workdir.setText(path)

    def search_contacts(self):
        keyword, ok = QInputDialog.getText(self, '查找微信会话', '输入联系人或群名称（只读查询）：')
        if not ok or not keyword.strip(): return
        account = self.account.text().strip()
        def search():
            from agent_bridge.channels.wechat_database import open_wechat_database
            db = open_wechat_database(account)
            db.workdir = str(self.control.settings().state_dir / 'panel-db-cache')
            Path(db.workdir).mkdir(parents=True, exist_ok=True)
            return db.search_contact(keyword.strip())
        def select(results):
            if not results:
                self.notice.setText('未找到匹配的联系人或群。'); return
            labels = [f"{r.get('remark') or r.get('nick_name') or r['username']}  ·  {r['username']}" for r in results]
            label, ok = QInputDialog.getItem(self, '选择来源', '最多显示 50 个匹配结果', labels, 0, False)
            if ok:
                r = results[labels.index(label)]; user = r['username']
                self.add_source(dict(conversation=user, label=r.get('remark') or r.get('nick_name') or user))
                self.nav_buttons['来源与会话'].click()
        self.task(search, select); self.notice.setText('正在只读查找微信会话…')

    def credential_status(self):
        a = bool(user_environment(self.bot_id_key)); b = bool(user_environment(self.bot_secret_key))
        self.credentials_status.setText(f"Bot ID {'已配置' if a else '未配置'}  ·  Secret {'已配置' if b else '未配置'}")

    def save_credentials(self):
        try:
            for name, value in ((self.bot_id_key, self.bot_value.text().strip()),
                                (self.bot_secret_key, self.secret_value.text().strip())):
                if value: save_environment(name, value)
            self.bot_value.clear(); self.secret_value.clear(); self.credential_status()
            self.notice.setText('凭据已保存，重启服务后生效。')
        except Exception as exc: self.notice.setText(str(exc))

    def bind_group(self):
        if self.control.processes():
            self.notice.setText('请先停止服务再绑定，避免机器人重复连接。'); return
        if not user_environment(self.bot_id_key) or not user_environment(self.bot_secret_key):
            self.notice.setText('请先保存 Bot ID 和 Secret。'); return
        self.binding_note.show()
        code = 'bridge-' + secrets.token_hex(4)
        self.binding_note.setText(f'正在连接。请在目标企业微信群 @机器人 并发送：{code}\n匹配后会发送一条连接测试消息；等待最多 5 分钟。')
        self.probe = QProcess(self); self.probe.setWorkingDirectory(str(self.control.root))
        env = QProcessEnvironment.systemEnvironment()
        env.insert('WECOM_BOT_ID', user_environment(self.bot_id_key))
        env.insert('WECOM_BOT_SECRET', user_environment(self.bot_secret_key)); env.insert('PYTHONIOENCODING', 'utf-8')
        self.probe.setProcessEnvironment(env)
        self.probe_output = self.control.config.parent / '.agent-bridge-panel-target.json'
        self.probe_output.unlink(missing_ok=True)
        self.probe.finished.connect(self.binding_finished)
        self.probe.errorOccurred.connect(lambda _: self.binding_note.setText('绑定进程异常，请取消后重试。'))
        self.probe.start(python_executable(), ['-u', '-m', 'agent_bridge.relay.aibot', '--output', str(self.probe_output), '--code', code, '--timeout', '300'])
        self.cancel_bind.setEnabled(True); self.update_buttons()

    def cancel_binding(self):
        if self.probe: self.probe.kill()

    def binding_finished(self, code, status):
        process = self.probe; self.probe = None
        self.cancel_bind.setEnabled(False)
        if code == 0 and self.probe_output.exists():
            value = json.loads(self.probe_output.read_text(encoding='utf-8'))
            self.chat_id.setText(value['chat_id']); self.binding_note.setText('目标群已识别，连接测试已发送。点击“保存并重启”应用。')
        else: self.binding_note.setText('绑定未完成或测试发送未确认；原目标群配置保留。')
        self.probe_output.unlink(missing_ok=True)
        process.deleteLater(); self.update_buttons()

    def open_path(self, path):
        path = (self.control.config.parent / path).resolve()
        if not path.exists(): self.notice.setText('路径尚未创建。'); return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def show_panel(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def enable_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = QIcon(str(Path(__file__).resolve().parents[1] / 'assets/manager-tray.png'))
        self.setWindowIcon(icon)
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip('Agent Bridge · ' + self.badge.text())
        menu = QMenu(self)
        menu.addAction('打开管理面板', self.show_panel)
        prompts = menu.addAction('Bridge 附加提示词')
        prompts.triggered.connect(self.show_panel)
        prompts.triggered.connect(self.show_prompts)
        menu.addSeparator()
        menu.addAction('退出面板（服务继续运行）', self.exit_panel)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.tray_activated)
        self.tray.show()
        QApplication.instance().setQuitOnLastWindowClosed(False)

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_panel()

    def exit_panel(self):
        self.show_panel()
        self.quitting = True
        if self.close():
            QApplication.instance().quit()
        else:
            self.quitting = False

    def closeEvent(self, event):
        if self.tray is not None and not self.quitting and QSystemTrayIcon.isSystemTrayAvailable():
            self.hide(); event.ignore(); return
        if self.future is not None:
            self.notice.setText('正在处理操作，请完成后关闭。'); event.ignore(); return
        if self.dirty and QMessageBox.question(self, '未保存修改', '关闭面板并放弃未保存的修改？正在运行的服务将继续运行。') != QMessageBox.Yes:
            event.ignore(); return
        self.cancel_binding(); self.timer.stop(); self.pool.shutdown(wait=False)
        self.assets.shutdown(wait=False, cancel_futures=True)
        if self.tray is not None: self.tray.hide()
        QApplication.instance().setQuitOnLastWindowClosed(True)
        event.accept()


def main():
    parser = argparse.ArgumentParser(description='企微回复管理面板')
    parser.add_argument('--config', default='config.wecom.yaml')
    parser.add_argument('--prompts', action='store_true', help='直接打开 Bridge 附加提示词')
    args = parser.parse_args()
    app = QApplication.instance() or QApplication(sys.argv)
    config = Path(args.config).resolve()
    lock = QLockFile(str(config) + '.panel.lock')
    if not lock.tryLock(100):
        Path(str(config) + '.panel.activate').write_text('prompts' if args.prompts else '', encoding='utf-8')
        return 0
    try:
        window = RelayPanel(config)
    except Exception as exc:
        QMessageBox.critical(None, '无法打开管理面板', str(exc)); return 1
    if args.prompts:
        window.show_prompts()
    window.enable_tray()
    window.show()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
