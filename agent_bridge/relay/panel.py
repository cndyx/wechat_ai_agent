"""Qt management panel for the WeChat, WeCom and iLink relay."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import sys

from PySide6.QtCore import QLockFile, QProcess, QProcessEnvironment, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QFormLayout, QHBoxLayout,
    QCheckBox, QDialog, QHeaderView, QInputDialog, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
    QMenu, QSystemTrayIcon, QStackedWidget, QSizePolicy, QAbstractItemView)

from .panel_control import PanelControl, python_executable, save_environment, user_environment
from .settings import Settings, AddedPrompts, ADDED_PROMPT_LABELS
from .log_view import log_text, recent_activity


class RelayPanel(QMainWindow):
    def __init__(self, config):
        super().__init__()
        self.control = PanelControl(config)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.future = None
        self.status_future = None
        self.callback = None
        self.dirty = False
        self.loading = True
        self.probe = None
        self.running = False
        self.tray = None
        self.quitting = False
        self.activate_path = Path(str(self.control.config) + '.panel.activate')
        self.setWindowTitle('Agent Bridge · 消息桥接管理')
        self.resize(1080, 800)
        self.setMinimumSize(900, 680)
        root = QWidget(); self.setCentralWidget(root)
        layout = QVBoxLayout(root); layout.setContentsMargins(20, 16, 20, 14); layout.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel('Agent Bridge'); title.setObjectName('title'); header.addWidget(title)
        subtitle = QLabel('消息桥接管理'); subtitle.setObjectName('hint'); header.addWidget(subtitle)
        header.addStretch(); self.badge = QLabel('正在读取状态'); self.badge.setObjectName('badge'); header.addWidget(self.badge)
        layout.addLayout(header)
        route = QLabel('连接个人微信、iLink 与企业微信，统一管理来源、会话和回复。')
        route.setWordWrap(True); route.setObjectName('hint'); layout.addWidget(route)
        self.tabs = QTabWidget(); layout.addWidget(self.tabs, 1)
        self.build_overview(); self.build_sources(); self.build_destination(); self.build_agent(); self.build_added_prompts(); self.build_daily(); self.build_logs()
        self.notice = QLabel('就绪'); self.notice.setWordWrap(True); self.notice.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.notice.setObjectName('notice'); layout.addWidget(self.notice)
        footer = QHBoxLayout()
        self.save_state = QLabel('已保存'); footer.addWidget(self.save_state)
        path = QLabel(self.control.config.name); path.setToolTip(str(self.control.config)); path.setObjectName('hint')
        footer.addWidget(path, 1)
        self.save_button = self.button('保存配置', self.save)
        self.restart_button = self.button('保存并重启', self.restart); self.restart_button.setObjectName('primary')
        footer.addWidget(self.save_button); footer.addWidget(self.restart_button); layout.addLayout(footer)
        self.save_shortcut = QShortcut(QKeySequence.Save, self); self.save_shortcut.activated.connect(self.save)
        self.save_button.setToolTip('Ctrl+S · 新增来源、名称和出口可直接保存生效')
        self.restart_button.setToolTip('保存全部设置并重新启动服务')
        self.setStyleSheet('''
            QWidget {font-family:"Microsoft YaHei UI";font-size:13px;color:#243647;background:#f5f7fa;}
            QLabel {background:transparent;} QLabel#title {font-size:25px;font-weight:700;color:#122b3b;}
            QLabel#heading {font-size:16px;font-weight:600;color:#173b49;padding-top:4px;}
            QLabel#badge {padding:7px 14px;border-radius:12px;background:#e8edf2;color:#526575;}
            QLabel#badge[state="running"] {background:#dff3eb;color:#12654b;}
            QLabel#badge[state="error"] {background:#fde9e7;color:#a5352c;}
            QLabel#badge[state="starting"] {background:#fff1d9;color:#8c5b10;}
            QLabel#hint {color:#687b8c;font-size:12px;}
            QLabel#notice {color:#456073;padding:6px 0;}
            QLabel#metric {font-size:23px;font-weight:600;color:#173b49;}
            QWidget#card {background:#fff;border:1px solid #dce4eb;border-radius:9px;}
            QScrollArea {border:0;} QScrollArea>QWidget>QWidget {background:#fff;}
            QTabWidget::pane {border:1px solid #dce4eb;border-radius:8px;background:#fff;}
            QTabBar::tab {padding:11px 13px;margin-right:3px;background:transparent;border-bottom:3px solid transparent;color:#637787;}
            QTabBar::tab:selected {border-bottom:3px solid #0f766e;color:#0f766e;font-weight:600;}
            QTabBar::tab:hover {background:#eaf2f2;}
            QLineEdit,QPlainTextEdit,QTableWidget,QSpinBox,QComboBox {background:#fff;border:1px solid #ced9e2;border-radius:5px;padding:7px;selection-background-color:#c9e9e3;selection-color:#183d39;}
            QLineEdit:focus,QPlainTextEdit:focus,QTableWidget:focus,QComboBox:focus {border:1px solid #198779;}
            QLineEdit:disabled,QPlainTextEdit:disabled,QComboBox:disabled {background:#f1f4f6;color:#8b98a4;}
            QTableWidget {alternate-background-color:#f7f9fb;gridline-color:#edf1f5;}
            QTableWidget::item {padding:4px;border-bottom:1px solid #edf1f5;}
            QHeaderView::section {background:#eff4f7;color:#526b7d;padding:9px;border:0;font-weight:600;}
            QPushButton {background:#fff;border:1px solid #ced9e2;border-radius:6px;padding:8px 13px;}
            QPushButton:hover {background:#e9f4f1;border-color:#72ada2;} QPushButton:pressed {background:#d9ebe7;}
            QPushButton:disabled {color:#98a5b5;background:#f1f4f6;border-color:#e2e7ec;}
            QPushButton#primary {background:#0f766e;color:#fff;border:1px solid #0f766e;}
            QPushButton#primary:hover {background:#0b655e;} QPushButton#primary:disabled {background:#e4edec;border-color:#e4edec;color:#98a5b5;}
            QCheckBox {spacing:8px;background:transparent;padding:4px 0;}
            QCheckBox::indicator {width:15px;height:15px;border:1px solid #9bacba;border-radius:3px;background:#fff;}
            QCheckBox::indicator:checked {background:#0f766e;border-color:#0f766e;image:url("CHECK_ICON");}
            QCheckBox::indicator:disabled {background:#edf1f4;border-color:#d2dce4;}
            QMenu {background:#fff;border:1px solid #ced9e2;padding:5px;}
            QMenu::item {padding:8px 22px;} QMenu::item:selected {background:#e9f4f1;}
        '''.replace('CHECK_ICON', (Path(__file__).resolve().parents[1] / 'assets/check.svg').as_posix()))
        self.populate(self.control.read())
        self.timer = QTimer(self); self.timer.setInterval(500); self.timer.timeout.connect(self.poll); self.timer.start()
        self.ticks = 0
        self.refresh()

    def button(self, text, action):
        button = QPushButton(text); button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed); button.clicked.connect(action); return button

    def page(self, title):
        body = QWidget(); box = QVBoxLayout(body); box.setContentsMargins(20, 16, 20, 18); box.setSpacing(12)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setWidget(body)
        self.tabs.addTab(scroll, title)
        return box

    @staticmethod
    def hint(text):
        label = QLabel(text); label.setWordWrap(True); label.setObjectName('hint'); return label

    def section(self, box, title, description=''):
        label = QLabel(title); label.setObjectName('heading'); box.addWidget(label)
        if description: box.addWidget(self.hint(description))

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
                self.dirty = self.form_data() != self.saved_form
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
        row.addWidget(self.button('检查已保存配置', self.check)); row.addStretch(); box.addLayout(row)
        self.summary = self.hint('正在读取服务状态…'); box.addWidget(self.summary)
        self.section(box, '最近活动')
        self.activity = QPlainTextEdit(); self.activity.setReadOnly(True); self.activity.setMinimumHeight(100); self.activity.setMaximumHeight(180)
        self.activity.setPlaceholderText('收到请求后，这里显示处理进度与发送结果。'); box.addWidget(self.activity, 1)
        self.section(box, '工作目录')
        form = self.form()
        self.account = self.action_field(form, '微信账号目录', self.choose_account)
        self.workdir = self.action_field(form, 'Codex 工作目录', self.choose_workdir)
        self.state_dir = self.action_field(form, '数据目录', lambda: self.open_path(self.state_dir.text()), '打开')
        box.addLayout(form)
        box.addWidget(self.hint('关闭面板后服务继续运行。停止或重启会清空待处理的内存消息，请在空闲时操作。'))
        row = QHBoxLayout()
        row.addWidget(self.button('打开附件缓存', lambda: self.open_path(self.control.settings().state_dir / 'media')))
        row.addStretch(); box.addLayout(row)

    def build_sources(self):
        box = self.page('来源与会话')
        self.section(box, '接入来源', '管理个人微信、iLink 和企微会话。双击单元格编辑，右键复制 ID。')
        toolbar = QHBoxLayout()
        self.source_search = QLineEdit(); self.source_search.setPlaceholderText('搜索名称、会话 ID 或消息出口')
        self.source_search.setClearButtonEnabled(True); self.source_search.textChanged.connect(self.filter_sources)
        toolbar.addWidget(self.source_search, 1)
        self.source_count = self.hint(''); toolbar.addWidget(self.source_count)
        toolbar.addWidget(self.button('新增来源', lambda: self.add_source({})))
        self.ilink_login = self.button('接入 iLink', self.login_ilink); self.ilink_login.setObjectName('primary')
        toolbar.addWidget(self.ilink_login); toolbar.addWidget(self.button('查找微信会话', self.search_contacts))
        box.addLayout(toolbar)
        self.sources = QTableWidget(0, 5)
        self.sources.setHorizontalHeaderLabels(['会话 ID', '显示名称', '消息出口', 'Codex 会话', '独立提示词'])
        self.sources.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.sources.horizontalHeader().setStretchLastSection(True)
        self.sources.setColumnWidth(0, 205); self.sources.setColumnWidth(1, 125); self.sources.setColumnWidth(2, 185)
        self.sources.setColumnWidth(3, 185); self.sources.setMinimumHeight(240)
        self.sources.setAlternatingRowColors(True); self.sources.setWordWrap(False)
        self.sources.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sources.setSelectionMode(QAbstractItemView.SingleSelection)
        self.sources.setContextMenuPolicy(Qt.CustomContextMenu)
        self.sources.customContextMenuRequested.connect(self.source_menu)
        self.sources.verticalHeader().setDefaultSectionSize(40); self.sources.verticalHeader().setVisible(False)
        self.sources.setShowGrid(False)
        self.sources.itemSelectionChanged.connect(self.update_buttons)
        self.sources.itemChanged.connect(self.changed); box.addWidget(self.sources, 1)
        row = QHBoxLayout()
        self.source_prompt_button = self.button('编辑提示词', self.edit_source_instructions)
        self.remove_source_button = self.button('移除来源', self.remove_source)
        self.move_up_button = self.button('上移', lambda: self.move_source(-1))
        self.move_down_button = self.button('下移', lambda: self.move_source(1))
        for button in (self.source_prompt_button, self.remove_source_button, self.move_up_button, self.move_down_button): row.addWidget(button)
        self.session_button = QPushButton('会话操作'); menu = QMenu(self.session_button)
        self.session_actions = []
        for label, action in (('重置 Codex 会话', self.reset_session), ('检查会话占用', lambda: self.session_access(False)), ('解除会话占用', lambda: self.session_access(True))):
            item = menu.addAction(label); item.triggered.connect(action); self.session_actions.append(item)
        self.session_button.setMenu(menu); row.addWidget(self.session_button)
        row.addStretch(); box.addLayout(row)
        box.addWidget(self.hint('出口留空使用默认路由；灰色出口与会话 ID 由服务自动提供。个人微信私聊可填写 iLink 出口，群聊可填写企微出口。\n独立提示词留空使用默认，支持 <DP> / <DPG> / <GPT>。群消息静默 3 分钟后处理，触发前缀可立即处理。'))

    def filter_sources(self, *_):
        query = self.source_search.text().strip().casefold()
        visible = 0
        for row in range(self.sources.rowCount()):
            match = not query or any(query in self.sources.item(row, col).text().casefold() for col in range(5))
            self.sources.setRowHidden(row, not match); visible += match
        total = self.sources.rowCount()
        self.source_count.setText(f'{visible} / {total} 个来源' if query else f'{total} 个来源')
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
            self.notice.setText('iLink 登录已保存并加入来源列表。新增服务点击“保存配置”即可接入；已有服务重新登录后需保存并重启。')
        else: self.ilink_note.setText('登录未完成或二维码已过期，请关闭后重试。')
        process.deleteLater(); self.update_buttons()

    def build_destination(self):
        box = self.page('企业微信')
        self.section(box, '群目标与账号', '管理群接收群聊回复和每日简报；各来源的消息出口可单独设置。')
        form = self.form(); self.bot_form = form
        self.chat_id = self.field(form, '企微管理群 ID')
        self.chat_id.setPlaceholderText('填写已绑定的群 ID，或使用下方识别绑定')
        self.accounts_file = self.action_field(form, '公司账号映射 YAML', self.edit_accounts, '编辑…')
        self.discover_groups = QCheckBox('发现新个人微信群时通知管理群')
        self.discover_groups.stateChanged.connect(self.changed); form.addRow(self.discover_groups)
        box.addLayout(form)
        self.bind_button = self.button('识别并绑定企业微信群', self.bind_group)
        self.cancel_bind = self.button('取消绑定', self.cancel_binding); self.cancel_bind.setEnabled(False)
        row = QHBoxLayout(); row.addWidget(self.bind_button); row.addWidget(self.cancel_bind); row.addStretch(); box.addLayout(row)
        self.binding_note = self.hint('先保存机器人凭据并停止服务，再在目标群发送测试码完成绑定。')
        self.binding_note.setTextInteractionFlags(Qt.TextSelectableByMouse); box.addWidget(self.binding_note)

        self.section(box, '机器人凭据', '凭据单独保存到当前 Windows 用户环境变量，重启服务后生效。')
        form = self.form()
        self.bot_env = self.field(form, 'Bot ID 环境变量', 'WECOM_BOT_ID')
        self.secret_env = self.field(form, 'Secret 环境变量', 'WECOM_BOT_SECRET')
        self.bot_value = QLineEdit(); self.bot_value.setEchoMode(QLineEdit.Password); self.bot_value.setPlaceholderText('留空保留已有值')
        self.secret_value = QLineEdit(); self.secret_value.setEchoMode(QLineEdit.Password); self.secret_value.setPlaceholderText('留空保留已有值')
        form.addRow('设置 Bot ID', self.bot_value); form.addRow('设置 Secret', self.secret_value)
        box.addLayout(form)
        self.credentials_status = self.hint(''); box.addWidget(self.credentials_status)
        self.credentials_button = self.button('保存凭据', self.save_credentials)
        row = QHBoxLayout(); row.addWidget(self.credentials_button); row.addStretch(); box.addLayout(row)
        box.addWidget(self.hint('企微私聊自动接入。管理群引用来源回复并 @机器人可继续追问；未引用的 @请求进入已启用的每日简报对话。'))
        box.addStretch()

    def build_agent(self):
        box = self.page('Codex 与附件')
        self.section(box, '模型与触发', '模型任务持续执行至完成；需要中止时在对应会话发送 /new。')
        form = self.form(); self.group_prefix = self.field(form, '群聊触发前缀', '/ai')
        self.group_prefix.setMaximumWidth(200)
        self.group_prefix.setToolTip('所有个人微信群统一使用；私聊和 iLink 不使用前缀。')
        self.model = self.field(form, '模型'); self.model.setPlaceholderText('留空使用默认模型')
        box.addLayout(form)
        self.section(box, '默认提示词', '来源独立提示词可引用下方默认内容；修改后保存并重启生效。')
        prompt_tabs = QTabWidget(); prompt_tabs.setDocumentMode(True); box.addWidget(prompt_tabs, 1)
        for attr, title, hint in (
            ('private_instructions', '公司私聊 <DP>', 'iLink / 企业微信私聊默认使用；独立提示词可覆盖。'),
            ('instructions', '群聊 <DPG>', '群聊及每日简报默认使用。'),
            ('general_instructions', '通用助手 <GPT>', '用于非公司业务，在会话独立提示词中引用 <GPT>。'),
        ):
            page = QWidget(); content = QVBoxLayout(page)
            content.setContentsMargins(12, 12, 12, 12); content.setSpacing(8)
            content.addWidget(self.hint(hint))
            editor = QPlainTextEdit(); editor.setMinimumHeight(160)
            editor.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            editor.setAccessibleName(title + '默认提示词'); editor.textChanged.connect(self.changed)
            setattr(self, attr, editor); content.addWidget(editor, 1); prompt_tabs.addTab(page, title)
        box.addWidget(self.hint('附件：个微读取本地图片、文件和转发缓存；iLink 接收图片、文件及平台提供的语音转写，并交付生成的图片与文件。\nCodex 使用完全访问、免审批；个人微信保持只读。'))

    def build_added_prompts(self):
        box = self.page('附加提示词')
        self.section(box, '按场景编辑', '选择场景后编辑附加说明，留空关闭该项；修改后保存并重启生效。')
        self.added_editors = {}
        self.added_choice = QComboBox(); self.added_choice.addItems(list(ADDED_PROMPT_LABELS.values()))
        self.added_choice.setAccessibleName('附加提示词场景')
        form = self.form(); form.addRow('应用场景', self.added_choice); box.addLayout(form)
        self.added_stack = QStackedWidget(); box.addWidget(self.added_stack, 1)
        for name in ADDED_PROMPT_LABELS:
            editor = QPlainTextEdit(); editor.setMinimumHeight(280)
            editor.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            editor.setPlaceholderText('留空关闭此场景的附加说明')
            editor.setAccessibleName(ADDED_PROMPT_LABELS[name]); editor.textChanged.connect(self.changed)
            self.added_editors[name] = editor; self.added_stack.addWidget(editor)
        self.added_choice.currentIndexChanged.connect(self.added_stack.setCurrentIndex)
        box.addWidget(self.hint('<DP> 公司私聊默认 · <DPG> 群聊默认 · <GPT> 通用助手。消息正文、引用内容、附件路径和简报范围由程序填入。'))

    def build_logs(self):
        box = self.page('运行日志')
        self.section(box, '运行日志', '按来源、任务 ID 或关键词定位处理记录。暂停只停止自动更新，仍可手动刷新和切换文件。')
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
        self.log_status = self.hint('最近约 40 KB · 每 2 秒自动更新'); box.addWidget(self.log_status)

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
        self.section(box, '每日简报', '汇总已接入来源，使用独立 Codex 对话，结果发送到企微管理群。')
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
        self.section(settings_box, '生成计划')
        form = self.form()
        self.daily_skills = self.action_field(form, '业务技能仓库', self.choose_daily_skills)
        self.daily_time = self.field(form, '北京时间 HH:MM', '20:00')
        self.daily_time.setPlaceholderText('留空仅手动生成'); self.daily_time.setMaximumWidth(200)
        settings_box.addLayout(form)
        self.section(settings_box, '附加资料与要求', '本 bridge 的所有来源自动纳入；可按需补充其他 bridge 的消息档案。')
        form = self.form()
        self.daily_histories = QPlainTextEdit(); self.daily_histories.setMinimumHeight(64); self.daily_histories.setMaximumHeight(100)
        self.daily_histories.setPlaceholderText('其他 bridge 的 messages.jsonl 路径，每行一个')
        self.daily_histories.textChanged.connect(self.changed); form.addRow('其他消息档案', self.daily_histories)
        self.daily_instructions = QPlainTextEdit(); self.daily_instructions.setFixedHeight(86)
        self.daily_instructions.setPlaceholderText('留空使用群聊默认；<DP> 公司私聊，<DPG> 群聊，<GPT> 通用助手')
        self.daily_instructions.textChanged.connect(self.changed)
        form.addRow('独立提示词', self.daily_instructions); settings_box.addLayout(form)
        box.addWidget(self.daily_settings)
        box.addWidget(self.hint('服务运行时到点生成，忙碌时延后。进入推送后消费本次总结范围；生成期间的新消息留待下次。'))
        box.addStretch()

    def choose_daily_skills(self):
        path = QFileDialog.getExistingDirectory(self, '选择含 skills 目录的业务技能仓库')
        if path: self.daily_skills.setText(path)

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
        self.model.setText(raw.get('model') or '')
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
        self.daily_skills.setText(daily.get('skills_directory', ''))
        self.daily_time.setText(daily.get('time', '20:00'))
        self.daily_histories.setPlainText('\n'.join(daily.get('additional_histories', [])))
        self.sources.setRowCount(0)
        for item in raw.get('sources', []): self.add_source(item)
        bot = raw.get('aibot', {})
        self.chat_id.setText(bot.get('chat_id', ''))
        self.bot_env.setText(bot.get('bot_id_env', 'WECOM_BOT_ID'))
        self.secret_env.setText(bot.get('secret_env', 'WECOM_BOT_SECRET'))
        self.credential_status()
        self.saved_form = self.form_data()
        self.loading = False; self.dirty = False
        self.filter_sources()

    def add_source(self, source):
        self.sources.blockSignals(True)
        row = self.sources.rowCount(); self.sources.insertRow(row)
        for col, name in enumerate(('conversation', 'label', 'reply_to', 'session_id', 'instructions')):
            item = QTableWidgetItem(source.get(name) or '')
            self.sources.setItem(row, col, item)
        outlet = self.sources.item(row, 2)
        outlet.setData(Qt.UserRole, source.get('reply_to', ''))
        outlet.setData(Qt.UserRole + 1, outlet.text())
        session = self.sources.item(row, 3)
        session.setData(Qt.UserRole, source.get('session_id', ''))
        session.setData(Qt.UserRole + 1, session.text())
        self.sources.item(row, 0).setData(Qt.UserRole, source.get('ilink_account', ''))
        self.sources.blockSignals(False)
        if not self.loading: self.source_search.clear()
        self.sources.selectRow(row); self.changed()

    def source_menu(self, pos):
        item = self.sources.itemAt(pos)
        if item is None: return
        row = item.row(); menu = QMenu(self)
        for col, label in ((0, '复制会话 ID'), (2, '复制出口 ID'), (3, '复制 Codex 会话 ID')):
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

    def edit_source_instructions(self):
        row = self.sources.currentRow()
        if row < 0: return
        value, ok = QInputDialog.getMultiLineText(self, '独立提示词',
            '留空按会话类型使用默认；<DP> 公司私聊，<DPG> 群聊，<GPT> 通用助手。', self.sources.item(row, 4).text())
        if ok: self.sources.item(row, 4).setText(value)

    def remove_source(self):
        if self.sources.currentRow() >= 0:
            self.sources.removeRow(self.sources.currentRow()); self.changed()

    def form_data(self):
        raw = dict(self.raw)
        raw.pop("timeout", None)
        raw.update(personal_wechat_send=False, account=self.account.text().strip(),
            working_directory=self.workdir.text().strip(), state_dir=self.state_dir.text().strip(),
            group_prefix=self.group_prefix.text().strip(), model=self.model.text().strip() or None, instructions=self.instructions.toPlainText(),
            private_instructions=self.private_instructions.toPlainText(), general_instructions=self.general_instructions.toPlainText(), discover_groups=self.discover_groups.isChecked())
        if self.accounts_file.text().strip(): raw['accounts_file'] = self.accounts_file.text().strip()
        else: raw.pop('accounts_file', None)
        raw['added_prompts'] = {name: editor.toPlainText() for name, editor in self.added_editors.items()}
        raw['sources'] = []
        for row in range(self.sources.rowCount()):
            values = [self.sources.item(row, col).text().strip() for col in range(4)]
            if not any(values) and not self.sources.item(row, 4).text().strip():
                continue
            if not values[0] or not values[1]:
                raise ValueError(f'来源第 {row + 1} 行：请填写会话 ID 和显示名称。')
            source = dict(conversation=values[0], label=values[1])
            outlet = self.sources.item(row, 2)
            destination = outlet.data(Qt.UserRole) if outlet.text() == outlet.data(Qt.UserRole + 1) else values[2]
            if destination: source['reply_to'] = destination
            account = self.sources.item(row, 0).data(Qt.UserRole)
            if account: source['ilink_account'] = account
            session = self.sources.item(row, 3)
            value = session.data(Qt.UserRole) if session.text() == session.data(Qt.UserRole + 1) else values[3]
            if value: source['session_id'] = value
            if self.sources.item(row, 4).text().strip(): source['instructions'] = self.sources.item(row, 4).text()
            raw['sources'].append(source)
        raw['aibot'] = dict(chat_id=self.chat_id.text().strip(), bot_id_env=self.bot_env.text().strip(), secret_env=self.secret_env.text().strip())
        if self.daily_enabled.isChecked():
            raw['daily_briefing'] = dict(skills_directory=self.daily_skills.text().strip(),
                time=self.daily_time.text().strip(),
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
        if self.activate_path.exists():
            self.activate_path.unlink(missing_ok=True)
            self.show_panel()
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
        self.save_button.setEnabled(free)
        self.save_shortcut.setEnabled(free)
        self.restart_button.setEnabled(free)
        self.bind_button.setEnabled(free and not self.running)
        self.daily_button.setEnabled(free and self.running and self.daily_enabled.isChecked())
        self.save_state.setText('● 未保存修改' if self.dirty else '已保存')
        self.save_state.setStyleSheet('color:#9b6617;' if self.dirty else 'color:#687b8c;')
        row = self.sources.currentRow()
        selected = row >= 0 and not self.sources.isRowHidden(row) and bool(self.sources.selectedItems())
        self.source_prompt_button.setEnabled(selected)
        self.remove_source_button.setEnabled(selected)
        filtered = bool(self.source_search.text().strip())
        self.move_up_button.setEnabled(selected and not filtered and row > 0)
        self.move_down_button.setEnabled(selected and not filtered and row < self.sources.rowCount() - 1)
        for button in (self.move_up_button, self.move_down_button):
            button.setToolTip('清空搜索后调整来源顺序' if filtered else '调整来源顺序')
        self.session_button.setEnabled(selected and free and not self.running and not self.dirty)
        self.session_button.setToolTip('停止服务并保存配置后，可重置会话或检查占用')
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
        self.summary.setText('新增来源、名称和消息出口可直接保存生效；其余配置修改需保存并重启。')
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
            outlet.setToolTip(outlet.text() or '暂存，尚未绑定 iLink；可粘贴 iLink 会话 ID')
            outlet.setForeground(QColor('#8795a2' if not outlet.data(Qt.UserRole) and outlet.text() == outlet.data(Qt.UserRole + 1) else '#243647'))
            for col in (0, 1, 4):
                cell = self.sources.item(row, col); cell.setToolTip(cell.text())
        self.loading = was; self.filter_sources()

    def render_logs(self, *_):
        self.set_log(self.logs, log_text(self.log_view_text, self.log_search.text().strip(),
            self.log_errors.isChecked(), self.log_raw.isChecked()) or '暂无匹配日志')
        mode = '已暂停自动更新' if self.log_pause.isChecked() else '每 2 秒自动更新'
        self.log_status.setText(f'{self.log_kind.currentText()} · 最近约 40 KB · {mode}')

    @staticmethod
    def set_log(widget, text, newest_first=False):
        if widget.toPlainText() == text: return
        bar = widget.verticalScrollBar(); bottom = bar.value() >= bar.maximum(); old = bar.value()
        widget.setPlainText(text); bar.setValue(old if newest_first else bar.maximum() if bottom else old)

    def saved(self, _=None):
        self.raw = self.control.read(); self.saved_form = self.saving_form
        self.changed()
        self.notice.setText('配置已保存；仍有后续修改尚未保存。' if self.dirty else '配置已保存；运行中的服务会自动接入新增来源，应用结果见运行日志。')

    def save(self):
        if self.control.read() != self.raw:
            self.notice.setText('配置已由企微指令更新，请重新打开面板后再修改，避免覆盖新来源。'); return
        try:
            raw = self.form_data()
        except ValueError as exc:
            self.notice.setText(str(exc)); return
        self.saving_form = raw
        self.task(lambda: self.control.save(raw), self.saved)

    def restart(self):
        if self.control.read() != self.raw:
            self.notice.setText('配置已由企微指令更新，请重新打开面板后再修改，避免覆盖新来源。'); return
        try:
            raw = self.form_data()
        except ValueError as exc:
            self.notice.setText(str(exc)); return
        self.saving_form = raw
        self.task(lambda: self.control.save_restart(raw), self.saved)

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
        value, ok = QInputDialog.getMultiLineText(self, '公司账号表', '姓名、wechat_id、wecom_userid；消息出口在来源列表设置。保存后重启可接入新增来源。', original)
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
        if QMessageBox.question(self, '重置会话绑定', '解除所选来源的 Codex 绑定？旧对话将归档，下次请求创建新对话。') != QMessageBox.Yes: return
        self.task(lambda: self.control.reset_session(user), lambda _: (self.populate(self.control.read()), self.notice.setText('旧对话已归档；启动服务后下一次请求将创建新会话。')))

    def choose_account(self):
        path = QFileDialog.getExistingDirectory(self, '选择包含 db_storage 的微信账号目录')
        if path:
            if not (Path(path) / 'db_storage').is_dir():
                self.notice.setText('所选目录不包含 db_storage，请选择账号目录。'); return
            self.account.setText(Path(path).name)

    def choose_workdir(self):
        path = QFileDialog.getExistingDirectory(self, '选择 Codex 工作目录')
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
        self.task(search, select); self.notice.setText('正在只读查找微信会话…')

    def credential_status(self):
        a = bool(user_environment(self.bot_env.text())); b = bool(user_environment(self.secret_env.text()))
        self.credentials_status.setText(f"已保存凭据：Bot ID {'已配置' if a else '未配置'}，Secret {'已配置' if b else '未配置'}。值不回显、不写入 YAML。")

    def save_credentials(self):
        try:
            for name, value in ((self.bot_env.text().strip(), self.bot_value.text().strip()), (self.secret_env.text().strip(), self.secret_value.text().strip())):
                if value: save_environment(name, value)
            self.bot_value.clear(); self.secret_value.clear(); self.credential_status()
            self.notice.setText('凭据已保存，重启服务后生效。')
        except Exception as exc: self.notice.setText(str(exc))

    def bind_group(self):
        if self.control.processes():
            self.notice.setText('请先停止服务再绑定，避免机器人重复连接。'); return
        if not user_environment(self.bot_env.text()) or not user_environment(self.secret_env.text()):
            self.notice.setText('请先保存 Bot ID 和 Secret。'); return
        code = 'bridge-' + secrets.token_hex(4)
        self.binding_note.setText(f'正在连接。请在目标企业微信群 @机器人 并发送：{code}\n匹配后会发送一条连接测试消息；等待最多 5 分钟。')
        self.probe = QProcess(self); self.probe.setWorkingDirectory(str(self.control.root))
        env = QProcessEnvironment.systemEnvironment()
        env.insert('WECOM_BOT_ID', user_environment(self.bot_env.text()))
        env.insert('WECOM_BOT_SECRET', user_environment(self.secret_env.text())); env.insert('PYTHONIOENCODING', 'utf-8')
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
        if self.tray is not None: self.tray.hide()
        QApplication.instance().setQuitOnLastWindowClosed(True)
        event.accept()


def main():
    parser = argparse.ArgumentParser(description='企微回复管理面板')
    parser.add_argument('--config', default='config.wecom.yaml')
    args = parser.parse_args()
    app = QApplication.instance() or QApplication(sys.argv)
    config = Path(args.config).resolve()
    lock = QLockFile(str(config) + '.panel.lock')
    if not lock.tryLock(100):
        Path(str(config) + '.panel.activate').touch()
        return 0
    try:
        window = RelayPanel(config)
    except Exception as exc:
        QMessageBox.critical(None, '无法打开管理面板', str(exc)); return 1
    window.enable_tray()
    window.show()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
