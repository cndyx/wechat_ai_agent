"""Qt management panel for the receive-only WeChat → WeCom relay."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import sys

from PySide6.QtCore import QLockFile, QProcess, QProcessEnvironment, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QIcon, QPixmap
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
        self.setWindowTitle('Agent Bridge · 企微回复管理面板')
        self.resize(1080, 800)
        self.setMinimumSize(900, 680)
        root = QWidget(); self.setCentralWidget(root)
        layout = QVBoxLayout(root); layout.setContentsMargins(20, 16, 20, 14); layout.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel('Agent Bridge'); title.setObjectName('title'); header.addWidget(title)
        header.addStretch(); self.badge = QLabel('正在读取状态'); self.badge.setObjectName('badge'); header.addWidget(self.badge)
        layout.addLayout(header)
        route = QLabel('个微群 → 企微　｜　个微私聊 → iLink 下次请求　｜　iLink / 企微私聊 → 原会话回复')
        route.setWordWrap(True); route.setObjectName('hint'); layout.addWidget(route)
        self.tabs = QTabWidget(); layout.addWidget(self.tabs, 1)
        self.build_overview(); self.build_sources(); self.build_destination(); self.build_agent(); self.build_added_prompts(); self.build_daily(); self.build_logs()
        self.notice = QLabel(''); self.notice.setWordWrap(True); layout.addWidget(self.notice)
        footer = QHBoxLayout()
        path = QLabel(str(self.control.config)); path.setTextInteractionFlags(Qt.TextSelectableByMouse); path.setWordWrap(True); path.setObjectName('hint')
        footer.addWidget(path, 1)
        self.save_button = self.button('保存配置', self.save)
        self.restart_button = self.button('保存并重启', self.restart); self.restart_button.setObjectName('primary')
        footer.addWidget(self.save_button); footer.addWidget(self.restart_button); layout.addLayout(footer)
        self.setStyleSheet('''
            QWidget {font-family:"Microsoft YaHei UI";font-size:13px;color:#172b3a;background:#f6f8fb;}
            QLabel {background:transparent;} QLabel#title {font-size:24px;font-weight:700;}
            QLabel#badge {padding:9px 16px;border-radius:10px;background:#e3f2ee;color:#14695e;}
            QLabel#hint {color:#60758a;font-size:12px;}
            QScrollArea {border:0;}
            QTableWidget {alternate-background-color:#f0f5f8;gridline-color:#e5ebf1;}
            QTabWidget::pane {border:1px solid #dbe3ec;border-radius:8px;}
            QTabBar::tab {padding:10px 14px;background:#e9eef4;border:0;}
            QTabBar::tab:selected {background:#fff;color:#087f75;}
            QLineEdit,QPlainTextEdit,QTableWidget,QSpinBox,QComboBox {background:white;border:1px solid #cbd5e1;border-radius:5px;padding:6px;selection-background-color:#b9e6dd;selection-color:#172b3a;}
            QHeaderView::section {background:#edf2f7;padding:8px;border:0;}
            QPushButton {background:white;border:1px solid #cbd5e1;border-radius:6px;padding:8px 12px;}
            QPushButton:hover {background:#e8f2f1;} QPushButton:disabled {color:#98a5b5;background:#eef1f5;}
            QPushButton#primary {background:#0f766e;color:white;border:0;}
            QPushButton#primary:disabled {background:#e8eef1;color:#98a5b5;}
        ''')
        self.populate(self.control.read())
        self.timer = QTimer(self); self.timer.setInterval(500); self.timer.timeout.connect(self.poll); self.timer.start()
        self.ticks = 0
        self.refresh()

    def button(self, text, action):
        button = QPushButton(text); button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed); button.clicked.connect(action); return button

    def page(self, title):
        body = QWidget(); box = QVBoxLayout(body); box.setContentsMargins(16, 14, 16, 14); box.setSpacing(10)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setWidget(body)
        self.tabs.addTab(scroll, title)
        return box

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
            self.dirty = True
            self.notice.setText('有未保存的修改；保存并重启后生效。')

    def build_overview(self):
        box = self.page('运行概览')
        self.summary = QLabel(); self.summary.setWordWrap(True); box.addWidget(self.summary)
        row = QHBoxLayout()
        self.start_button = self.button('启动服务', self.start); self.start_button.setObjectName('primary')
        self.stop_button = self.button('停止服务', self.stop)
        row.addWidget(self.start_button); row.addWidget(self.stop_button)
        row.addWidget(self.button('检查已保存配置', self.check)); row.addStretch(); box.addLayout(row)
        self.activity = QPlainTextEdit(); self.activity.setReadOnly(True); self.activity.setMinimumHeight(150); self.activity.setMaximumHeight(220)
        box.addWidget(QLabel('最近处理与发送结果')); box.addWidget(self.activity)
        form = QFormLayout()
        self.account = self.action_field(form, '微信账号目录', self.choose_account)
        self.workdir = self.action_field(form, 'Codex 工作目录', self.choose_workdir)
        self.state_dir = self.action_field(form, '数据目录', lambda: self.open_path(self.state_dir.text()), '打开')
        box.addLayout(form)
        box.addWidget(QLabel('关闭此面板不会停止服务。停止或重启会丢弃尚未处理的内存消息，请在空闲时操作。'))
        row = QHBoxLayout()
        row.addWidget(self.button('打开附件缓存', lambda: self.open_path(self.control.settings().state_dir / 'media')))
        row.addStretch(); box.addLayout(row); box.addStretch()

    def build_sources(self):
        box = self.page('微信来源与会话')
        label = QLabel('仅接收下表中的联系人和群。群普通消息进入背景，使用统一触发前缀立即处理，静默 3 分钟后自动判断是否回复。')
        label.setWordWrap(True); box.addWidget(label)
        self.sources = QTableWidget(0, 5)
        self.sources.setHorizontalHeaderLabels(['会话 ID', '显示名称', '消息出口', 'Codex 会话', '独立提示词'])
        self.sources.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.sources.horizontalHeader().setStretchLastSection(True)
        self.sources.setColumnWidth(0, 210); self.sources.setColumnWidth(1, 130); self.sources.setColumnWidth(2, 220)
        self.sources.setColumnWidth(3, 210); self.sources.setMinimumHeight(240)
        self.sources.setAlternatingRowColors(True); self.sources.setWordWrap(False)
        self.sources.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sources.setSelectionMode(QAbstractItemView.SingleSelection)
        self.sources.setContextMenuPolicy(Qt.CustomContextMenu)
        self.sources.customContextMenuRequested.connect(self.source_menu)
        self.sources.verticalHeader().setDefaultSectionSize(36)
        self.sources.itemChanged.connect(self.changed); box.addWidget(self.sources, 1)
        row = QHBoxLayout()
        row.addWidget(self.button('新增', lambda: self.add_source({})))
        self.ilink_login = self.button('接入 iLink', self.login_ilink)
        row.addWidget(self.ilink_login)
        row.addWidget(self.button('查找', self.search_contacts))
        row.addWidget(self.button('移除', self.remove_source))
        row.addWidget(self.button('上移', lambda: self.move_source(-1)))
        row.addWidget(self.button('下移', lambda: self.move_source(1)))
        row.addSpacing(8)
        row.addWidget(self.button('提示词', self.edit_source_instructions))
        row.addWidget(self.button('重置', self.reset_session))
        row.addWidget(self.button('检查占用', lambda: self.session_access(False)))
        row.addWidget(self.button('解除占用', lambda: self.session_access(True)))
        row.addStretch(); box.addLayout(row)
        note = QLabel('双击单元格编辑，右键复制 ID。个人微信出口填 iLink ID；群聊出口填企微 ID；留空使用默认路由。\nCodex 列可填写替换 ID；全新开始使用“重置”（需先停服务并保存）。提示词留空使用默认，支持 <DP> / <DPG> / <GPT>。')
        note.setWordWrap(True); box.addWidget(note)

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
            self.notice.setText('iLink 登录已保存并加入来源列表。点击“保存并重启”应用；同一服务重新登录会更新凭据。')
        else: self.ilink_note.setText('登录未完成或二维码已过期，请关闭后重试。')
        process.deleteLater(); self.update_buttons()

    def build_destination(self):
        box = self.page('企业微信')
        form = QFormLayout(); self.bot_form = form
        self.chat_id = self.field(form, '群聊回复 / 管理群 ID')
        self.accounts_file = self.action_field(form, '公司账号映射 YAML', self.edit_accounts, '编辑…')
        self.discover_groups = QCheckBox('发现新个人微信群时通知管理群')
        self.discover_groups.stateChanged.connect(self.changed); form.addRow(self.discover_groups)
        self.bot_env = self.field(form, 'Bot ID 环境变量', 'WECOM_BOT_ID')
        self.secret_env = self.field(form, 'Secret 环境变量', 'WECOM_BOT_SECRET')
        self.bot_value = QLineEdit(); self.bot_value.setEchoMode(QLineEdit.Password); self.bot_value.setPlaceholderText('留空保留已有值')
        self.secret_value = QLineEdit(); self.secret_value.setEchoMode(QLineEdit.Password); self.secret_value.setPlaceholderText('留空保留已有值')
        form.addRow('设置 Bot ID', self.bot_value); form.addRow('设置 Secret', self.secret_value)
        box.addLayout(form)
        self.credentials_status = QLabel(); self.credentials_status.setWordWrap(True); box.addWidget(self.credentials_status)
        self.credentials_button = self.button('保存凭据到当前 Windows 用户环境变量', self.save_credentials)
        box.addWidget(self.credentials_button)
        self.bind_button = self.button('识别并绑定企业微信群', self.bind_group)
        self.cancel_bind = self.button('取消绑定', self.cancel_binding); self.cancel_bind.setEnabled(False)
        row = QHBoxLayout(); row.addWidget(self.bind_button); row.addWidget(self.cancel_bind); row.addStretch(); box.addLayout(row)
        self.binding_note = QLabel('绑定需要先停止服务。在目标群发送面板给出的测试码，机器人会发送一条连接测试消息。')
        self.binding_note.setWordWrap(True); self.binding_note.setTextInteractionFlags(Qt.TextSelectableByMouse); box.addWidget(self.binding_note)
        help_text = QLabel('智能机器人群聊回复到管理群，个人微信私聊按消息出口合并到对应的下一次 iLink 请求。企微私聊会自动接入。\n引用带“来源 / 任务”标题的回复并 @机器人，新要求交给该来源当前绑定的 Codex 会话。来源名称须唯一。\n启用每日简报后，不引用消息的 @机器人请求交给每日简报子对话；普通问答不推进总结范围。')
        help_text.setWordWrap(True); box.addWidget(help_text)
        box.addStretch()

    def build_agent(self):
        box = self.page('Codex 与附件')
        form = QFormLayout(); self.group_prefix = self.field(form, '群聊触发前缀', '/ai')
        self.group_prefix.setMaximumWidth(200)
        self.group_prefix.setToolTip('所有个人微信群统一使用；私聊和 iLink 不使用前缀。')
        self.model = self.field(form, '模型（空白使用默认）')
        self.timeout = QSpinBox(); self.timeout.setRange(1, 3600); self.timeout.setSuffix(' 秒'); self.timeout.setMaximumWidth(200)
        self.timeout.valueChanged.connect(self.changed); form.addRow('单次处理超时', self.timeout); box.addLayout(form)
        prompt_tabs = QTabWidget(); box.addWidget(prompt_tabs, 1)
        for attr, title, hint in (
            ('private_instructions', '公司私聊 <DP>', 'iLink / 企业微信私聊默认使用；独立提示词可覆盖。'),
            ('instructions', '群聊 <DPG>', '群聊及每日简报默认使用。'),
            ('general_instructions', '通用助手 <GPT>', '用于非公司业务，在会话独立提示词中引用 <GPT>。'),
        ):
            page = QWidget(); content = QVBoxLayout(page)
            description = QLabel(hint); description.setWordWrap(True); content.addWidget(description)
            editor = QPlainTextEdit(); editor.setMinimumHeight(220); editor.textChanged.connect(self.changed)
            setattr(self, attr, editor); content.addWidget(editor, 1); prompt_tabs.addTab(page, title)
        status = QLabel('附件：支持单独图片、本地已下载文件、转发文字及已有缓存的内嵌图片。未下载附件明确标为不可读；视频、语音暂不解析。\n权限沿用当前授权：完全访问、免审批。个人微信发送器未启用。')
        status.setWordWrap(True); box.addWidget(status)

    def build_added_prompts(self):
        box = self.page('附加提示词')
        note = QLabel('以下说明只在标注场景中附加，留空则不附加该段文字。<DP> 引用公司私聊默认，<DPG> 引用群聊默认，<GPT> 引用通用助手。\n消息正文、引用内容、附件路径和范围清单仍由程序填入。每日简报的完成标记用于判断是否推进总结范围。')
        note.setWordWrap(True); box.addWidget(note)
        self.added_editors = {}
        self.added_choice = QComboBox(); self.added_choice.addItems(list(ADDED_PROMPT_LABELS.values()))
        self.added_choice.setAccessibleName('附加提示词场景'); box.addWidget(self.added_choice)
        self.added_stack = QStackedWidget(); box.addWidget(self.added_stack, 1)
        for name in ADDED_PROMPT_LABELS:
            editor = QPlainTextEdit(); editor.setMinimumHeight(240)
            editor.setAccessibleName(ADDED_PROMPT_LABELS[name]); editor.textChanged.connect(self.changed)
            self.added_editors[name] = editor; self.added_stack.addWidget(editor)
        self.added_choice.currentIndexChanged.connect(self.added_stack.setCurrentIndex)

    def build_logs(self):
        box = self.page('运行日志')
        self.log_kind = QComboBox(); self.log_kind.addItems(['relay.log', 'relay.stderr.log', 'relay.stdout.log'])
        self.log_kind.currentIndexChanged.connect(lambda: self.refresh())
        row = QHBoxLayout(); row.addWidget(self.log_kind); row.addWidget(self.button('刷新', self.refresh))
        row.addWidget(self.button('打开日志文件', lambda: self.open_path(self.control.settings().state_dir / self.log_kind.currentText())))
        row.addStretch(); box.addLayout(row)
        filters = QHBoxLayout()
        self.log_search = QLineEdit(); self.log_search.setPlaceholderText('搜索来源、任务 ID 或错误信息')
        self.log_errors = QCheckBox('仅看异常'); self.log_raw = QCheckBox('原始日志')
        self.log_pause = QCheckBox('暂停刷新')
        for widget in (self.log_search, self.log_errors, self.log_raw, self.log_pause): filters.addWidget(widget)
        box.addLayout(filters)
        self.log_search.textChanged.connect(self.render_logs)
        self.log_errors.toggled.connect(self.render_logs); self.log_raw.toggled.connect(self.render_logs)
        self.log_pause.toggled.connect(lambda paused: None if paused else self.refresh())
        self.log_view_text = ''
        self.logs = QPlainTextEdit(); self.logs.setReadOnly(True); box.addWidget(self.logs, 1)
        box.addWidget(QLabel('显示最近约 40 KB 运行日志；每日简报启用后，正文另存于数据目录 messages.jsonl。'))

    def build_daily(self):
        box = self.page('每日简报')
        self.daily_enabled = QCheckBox('启用每日简报与消息记录')
        self.daily_enabled.toggled.connect(self.changed); box.addWidget(self.daily_enabled)
        form = QFormLayout()
        self.daily_skills = self.action_field(form, '业务技能仓库', self.choose_daily_skills)
        self.daily_instructions = QPlainTextEdit(); self.daily_instructions.setFixedHeight(76)
        self.daily_instructions.setPlaceholderText('留空使用群聊默认；<DP> 公司私聊，<DPG> 群聊，<GPT> 通用助手')
        self.daily_instructions.textChanged.connect(self.changed)
        form.addRow('此对话的独立提示词', self.daily_instructions)
        self.daily_time = self.field(form, '每日时间（北京时间 HH:MM）', '20:00')
        self.daily_time.setPlaceholderText('留空仅手动生成'); self.daily_time.setMaximumWidth(200)
        self.daily_start = self.field(form, '首次起点（含时区，可留空）')
        self.daily_start.setPlaceholderText('留空从首次启用开始；初始化后不再改变起点')
        self.daily_timeout = QSpinBox(); self.daily_timeout.setRange(1, 7200); self.daily_timeout.setSuffix(' 秒'); self.daily_timeout.setMaximumWidth(200)
        self.daily_timeout.valueChanged.connect(self.changed); form.addRow('简报处理超时', self.daily_timeout)
        box.addLayout(form)
        box.addWidget(QLabel('其他 bridge 的 messages.jsonl（可选，每行一个路径；本 bridge 所有来源自动纳入）'))
        self.daily_histories = QPlainTextEdit(); self.daily_histories.setFixedHeight(58)
        self.daily_histories.textChanged.connect(self.changed); box.addWidget(self.daily_histories)
        self.daily_status = QLabel(); self.daily_status.setWordWrap(True)
        self.daily_status.setTextInteractionFlags(Qt.TextSelectableByMouse); box.addWidget(self.daily_status)
        row = QHBoxLayout()
        self.daily_button = self.button('立即生成简报', self.generate_briefing); row.addWidget(self.daily_button)
        row.addWidget(self.button('查看简报与范围文件', lambda: self.open_path(self.control.settings().state_dir / 'briefings')))
        row.addStretch(); box.addLayout(row)
        note = QLabel('使用独立 Codex 子对话，结果发到当前企业微信群。按技能完成总结和详细检查后才推进范围；发送结果单独显示。\n服务需保持运行；忙碌时延后执行，每天自动尝试一次，失败不自动重试。记录从启用时开始，不补造旧消息；停机和不可读附件范围明确注明。')
        note.setWordWrap(True); box.addWidget(note); box.addStretch()

    def choose_daily_skills(self):
        path = QFileDialog.getExistingDirectory(self, '选择含 skills 目录的业务技能仓库')
        if path: self.daily_skills.setText(path)

    def generate_briefing(self):
        if self.dirty:
            self.notice.setText('请先保存并重启，再生成简报。'); return
        self.task(self.control.request_briefing, lambda _: self.notice.setText('已请求生成；服务空闲后处理，结果和范围显示在每日简报页。'))

    def populate(self, raw):
        self.loading = True
        self.raw = raw
        self.account.setText(raw.get('account', ''))
        self.workdir.setText(raw.get('working_directory', 'agent-workspace'))
        self.state_dir.setText(raw.get('state_dir', 'relay-data'))
        self.model.setText(raw.get('model') or '')
        legacy = next((s.get('prefix') for s in raw.get('sources', []) if s.get('conversation', '').endswith('@chatroom') and s.get('prefix')), '/ai')
        self.group_prefix.setText(raw.get('group_prefix', legacy))
        self.timeout.setValue(int(raw.get('timeout', 600)))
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
        self.daily_start.setText(daily.get('start_at', ''))
        self.daily_timeout.setValue(int(daily.get('timeout', 1800)))
        self.daily_histories.setPlainText('\n'.join(daily.get('additional_histories', [])))
        self.sources.setRowCount(0)
        for item in raw.get('sources', []): self.add_source(item)
        bot = raw.get('aibot', {})
        self.chat_id.setText(bot.get('chat_id', ''))
        self.bot_env.setText(bot.get('bot_id_env', 'WECOM_BOT_ID'))
        self.secret_env.setText(bot.get('secret_env', 'WECOM_BOT_SECRET'))
        self.credential_status()
        self.loading = False; self.dirty = False

    def add_source(self, source):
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
        raw.update(personal_wechat_send=False, account=self.account.text().strip(),
            working_directory=self.workdir.text().strip(), state_dir=self.state_dir.text().strip(),
            group_prefix=self.group_prefix.text().strip(), model=self.model.text().strip() or None, timeout=self.timeout.value(), instructions=self.instructions.toPlainText(),
            private_instructions=self.private_instructions.toPlainText(), general_instructions=self.general_instructions.toPlainText(), discover_groups=self.discover_groups.isChecked())
        if self.accounts_file.text().strip(): raw['accounts_file'] = self.accounts_file.text().strip()
        else: raw.pop('accounts_file', None)
        raw['added_prompts'] = {name: editor.toPlainText() for name, editor in self.added_editors.items()}
        raw['sources'] = []
        for row in range(self.sources.rowCount()):
            values = [self.sources.item(row, col).text().strip() for col in range(4)]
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
                time=self.daily_time.text().strip(), start_at=self.daily_start.text().strip(),
                timeout=self.daily_timeout.value(),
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
        if self.ticks % 4 == 0 and self.future is None: self.refresh()

    def update_buttons(self):
        free = self.future is None and self.probe is None
        self.ilink_login.setEnabled(free)
        self.start_button.setEnabled(free and not self.running)
        self.stop_button.setEnabled(free and self.running)
        self.save_button.setEnabled(free and not self.running)
        self.restart_button.setEnabled(free)
        self.bind_button.setEnabled(free and not self.running)
        self.daily_button.setEnabled(free and self.running and self.daily_enabled.isChecked())

    def refresh(self):
        if self.future is not None or self.status_future is not None: return
        kind = self.log_kind.currentText()
        def fetch():
            snapshot = self.control.snapshot(); snapshot['view'] = self.control.tail(kind); return snapshot
        # Read-only polling must not disable action buttons or reject a click.
        self.status_future = self.pool.submit(fetch)

    def show_status(self, snapshot):
        if not self.dirty:
            current = self.control.read()
            if current != self.raw: self.populate(current)
        self.running = snapshot['running']; self.badge.setText(snapshot['state'])
        if self.tray is not None:
            self.tray.setToolTip('Agent Bridge · ' + snapshot['state'])
        self.summary.setText(f"服务：{snapshot['state']}\n已保存来源：{len(self.control.read().get('sources', []))} 个　｜　群静默处理：3 分钟")
        self.set_log(self.activity, recent_activity(snapshot['log']), newest_first=True)
        if not self.log_pause.isChecked():
            self.log_view_text = snapshot['view']
            self.render_logs()
        daily = snapshot.get('briefing', {})
        self.daily_status.setText(f"状态：{daily.get('status', '尚未生成')}　｜　发送：{daily.get('delivery', '—')}\n"
            f"独立会话：{daily.get('session_id', '首次生成时创建')}\n"
            f"首次起点：{daily.get('start', '尚未启用')}\n"
            f"已成功总结至：{daily.get('cutoff', '尚未完成')}\n"
            f"最近简报：{daily.get('report', '—')}")
        was = self.loading; self.loading = True
        for row in range(self.sources.rowCount()):
            user = self.sources.item(row, 0).text()
            item = self.sources.item(row, 3)
            if item.text() == item.data(Qt.UserRole + 1):
                value = item.data(Qt.UserRole) or snapshot['bindings'].get(user, '')
                item.setText(value); item.setData(Qt.UserRole + 1, value)
                item.setToolTip(value or '尚未创建；收到请求后自动创建')
            outlet = self.sources.item(row, 2)
            if outlet.text() == outlet.data(Qt.UserRole + 1):
                default = user if user.startswith(('ilink:', 'wecom:')) else 'wecom:' + self.chat_id.text().strip() if user.endswith('@chatroom') else ''
                value = outlet.data(Qt.UserRole) or default
                outlet.setText(value); outlet.setData(Qt.UserRole + 1, value)
            outlet.setToolTip(outlet.text() or '暂存，尚未绑定 iLink；可粘贴 iLink 会话 ID')
            for col in (0, 1, 4):
                cell = self.sources.item(row, col); cell.setToolTip(cell.text())
        self.loading = was; self.update_buttons()

    def render_logs(self, *_):
        self.set_log(self.logs, log_text(self.log_view_text, self.log_search.text().strip(),
            self.log_errors.isChecked(), self.log_raw.isChecked()) or '暂无匹配日志')

    @staticmethod
    def set_log(widget, text, newest_first=False):
        if widget.toPlainText() == text: return
        bar = widget.verticalScrollBar(); bottom = bar.value() >= bar.maximum(); old = bar.value()
        widget.setPlainText(text); bar.setValue(old if newest_first else bar.maximum() if bottom else old)

    def saved(self, _=None):
        self.raw = self.control.read(); self.dirty = self.form_data() != self.raw
        self.notice.setText('配置已保存；仍有后续修改尚未保存。' if self.dirty else '配置已保存；服务状态将在上方更新。')

    def save(self):
        if self.control.read() != self.raw:
            self.notice.setText('配置已由企微指令更新，请重新打开面板后再修改，避免覆盖新来源。'); return
        raw = self.form_data(); self.task(lambda: self.control.save(raw), self.saved)

    def restart(self):
        if self.control.read() != self.raw:
            self.notice.setText('配置已由企微指令更新，请重新打开面板后再修改，避免覆盖新来源。'); return
        raw = self.form_data(); self.task(lambda: self.control.save_restart(raw), self.saved)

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
            return db.search_contact(keyword.strip())[:50]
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
        path = Path(path)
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
