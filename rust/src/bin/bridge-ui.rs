#![windows_subsystem = "windows"]
//! The live panel manages one explicitly selected 2.0 directory. Preview stays offline.
#[path = "bridge-ui/avatars.rs"]
mod avatars;
#[path = "bridge-ui/clipboard.rs"]
mod clipboard;
#[path = "bridge-ui/desktop.rs"]
mod desktop;
#[path = "bridge-ui/directory.rs"]
mod directory;
#[path = "bridge-ui/enroll.rs"]
mod enroll;
#[path = "bridge-ui/pages/mod.rs"]
mod pages;
#[path = "bridge-ui/prompts.rs"]
mod prompts;
#[path = "bridge-ui/runtime.rs"]
mod runtime;
#[path = "bridge-ui/settings.rs"]
mod settings;
use anyhow::{Context, Result, bail};
use bridge::{
    codex_client::RateLimits,
    config::Config,
    editor::Editor,
    model::{
        Channel, Contact, ContactKind, Platform, Roles, SessionConfig, TriggerConfig,
        VIRTUAL_BRIEFING, VIRTUAL_SELF_OPS, VirtualChannel,
    },
    state::State,
    templates::Templates,
};
use runtime::{Runtime, Snapshot};
use settings::Settings;
use std::{env, path::PathBuf, rc::Rc};
use std::{path::Path, time::Duration};
use windows_reactor::*;

const PAGES: [&str; 10] = [
    "联系人",
    "用户消息",
    "模型提示词",
    "自助菜单",
    "预设角色",
    "运行概览",
    "渠道接入",
    "虚拟会话",
    "运行日志",
    "模型与消耗",
];
const OVERVIEW: usize = 5;
const CHANNELS: usize = 6;
const VIRTUAL: usize = 7;
const LOGS: usize = 8;
const MODEL: usize = 9;
const AUTO: GridLength = GridLength::Auto;
const FILL: GridLength = GridLength::STAR;

#[derive(Clone, PartialEq)]
struct Files {
    config: PathBuf,
    runtime: Option<PathBuf>,
    templates: Option<PathBuf>,
}
impl Files {
    fn parse() -> Result<Self> {
        let mut args = env::args_os().skip(1);
        if args.len() == 0 {
            let dir = env::current_exe()?
                .parent()
                .context("缺少程序目录")?
                .to_owned();
            let templates = dir.join("templates.yaml");
            return Ok(Self {
                config: dir.join("demo.yaml"),
                runtime: None,
                templates: templates.exists().then_some(templates),
            });
        }
        let mut config = None;
        let mut runtime = None;
        let mut templates = None;
        while let Some(arg) = args.next() {
            if arg == "--runtime" {
                let dir = PathBuf::from(args.next().context("缺少运行目录")?);
                runtime = Some(std::path::absolute(dir)?);
            } else if arg == "--config" {
                config = args.next().map(PathBuf::from);
            } else if arg == "--templates" {
                templates = Some(args.next().context("缺少独立模板文件路径")?.into());
            } else {
                bail!("用法为 bridge-ui --runtime DIR 或 --config FILE [--templates YAML]");
            }
        }
        if let Some(dir) = runtime {
            return Ok(Self {
                config: dir.join("bridge.yaml"),
                templates: Some(dir.join("templates.yaml")),
                runtime: Some(dir),
            });
        }
        let config = config.context("请选择 Bridge 配置文件")?;
        Ok(Self {
            config,
            templates,
            runtime: None,
        })
    }
}

#[derive(Clone)]
enum Action {
    CompactNavigation(bool),
    Page(usize),
    Search(Rc<str>),
    Select(usize, String),
    Edit(String, Rc<str>),
    InsertVar(String, String),
    InsertBaseVar(String, String),
    Reload,
    Revert,
    Save,
    ToggleJson,
    RestoreDefault,
    Preview,
    EditName,
    Link(enroll::Event),
    CopyId(String, String),
    PickWeChatQr,
    CheckWeChat,
    Change(Field, String),
    LoadModels,
    Tick,
    Refresh,
    FilterErrors,
    Pause,
    LogFile(usize),
    Drive(Operation),
    TriggerVirtual(String),
    ResetSession(String),
    AddContact(ContactKind),
    AddVirtualChannel,
    DeleteVirtualChannel(String),
    AddRole,
    DeleteRole(String),
    Open(PathBuf),
    Ignore,
}
#[derive(Clone, Copy)]
enum Operation {
    Check,
    Start,
    Stop,
    Restart,
    Confirm,
    Cancel,
}
#[derive(Clone)]
enum Field {
    Backend,
    Model,
    DefaultTier,
    TierModel(String),
    TierEffort(String),
    Prefix,
    Outlet,
    PreferSender(bool),
    WeChatAccount,
    WeChatQr,
    WeComName,
    VirtualEnabled(String, bool),
    VirtualName(String),
    VirtualIcon(String),
    VirtualCcTo(String),
    VirtualTriggerKind(String),
    VirtualDailyTime(String),
    VirtualHealthInterval(String),
    VirtualHealthCooldown(String),
    PendingGroupId,
    Label(String),
    Reply(String),
    MaterialsTo(String),
    Merge(String, bool),
    Notifications(String, bool),
    BindCodex(String, bool),
    BaseInstructions(String),
}

#[derive(Default)]
struct Panel {
    compact_navigation: bool,
    enrollment: enroll::Enrollment,
    editing_name: bool,
    name_input: ElementRef<TextBox>,
    avatars: std::collections::HashMap<String, EncodedImage>,
    wechat_nickname: Option<String>,
    wechat_avatar: Option<EncodedImage>,
    wechat_online: bool,
    templates: Option<Templates>,
    editor: Option<Editor>,
    page: usize,
    selected: String,
    search: String,
    draft: Option<String>,
    pending_role: Option<String>,
    status: String,
    config: Option<Config>,
    settings: Option<Settings>,
    saved: Option<Settings>,
    runtime: Option<Runtime>,
    snap: Snapshot,
    timer: Option<ComponentTimer>,
    confirm: Option<Operation>,
    restart: bool,
    preview: bool,
    models: Vec<String>,
    model_efforts: std::collections::BTreeMap<String, Vec<String>>,
    rate_limits: Option<RateLimits>,
    model_probed: bool,
    paused: bool,
    errors_only: bool,
    log_index: usize,
    log: String,
    log_path: Option<PathBuf>,
    bindings: std::collections::BTreeMap<String, String>,
}
impl Panel {
    fn reload(&mut self, files: &Files) -> Result<()> {
        let cfg = Config::load_with_templates(&files.config, files.templates.as_deref())?;
        let state = State::load(&cfg)?;
        let templates = Templates::new(&cfg.templates)?;
        let settings = Settings::load(&files.config)?;
        self.enrollment = Default::default();
        self.editing_name = false;
        self.templates = Some(templates);
        self.bindings = state.bindings;
        self.wechat_nickname = self.runtime.as_ref().and_then(|rt| {
            desktop::wechat_sdk_nickname(&rt.python, &cfg.state_dir, &cfg.wechat.account)
        });
        self.wechat_avatar = self.runtime.as_ref().and_then(|rt| {
            let owner = desktop::wechat_owner_wxid(&cfg.wechat.account);
            (!owner.is_empty())
                .then(|| avatars::contact(&rt.python, &cfg.state_dir, &owner))
                .flatten()
        });
        self.wechat_online = desktop::wechat_client_online();
        self.config = Some(cfg);
        self.avatars.clear();
        if self.page == 0 {
            self.load_avatars();
        }
        self.saved = Some(settings.clone());
        self.settings = Some(settings);
        self.draft = None;
        self.pending_role = None;
        self.status.clear();
        self.ensure_visible();
        // A valid runtime template can still use YAML syntax that the editor cannot preserve.
        self.editor = None;
        self.editor = files
            .templates
            .as_deref()
            .map(Editor::load)
            .transpose()
            .context("模板只读，无法编辑此格式")?;
        Ok(())
    }
    fn config_dirty(&self) -> bool {
        self.saved != self.settings
    }
    fn pending_only(&self) -> bool {
        matches!((&self.settings, &self.saved), (Some(a), Some(b))
            if a.channel_change.is_none() && a.pending_channels != b.pending_channels && a.config == b.config)
    }
    fn enrolling_new_contact(&self) -> bool {
        self.page == 0
            && self.pending().is_some()
            && self
                .selected_id()
                .and_then(|id| self.settings.as_ref()?.config.contact(id))
                .is_some_and(|c| c.channels.is_empty())
    }
    fn writable(&self) -> bool {
        self.runtime.is_some() && self.settings.is_some()
    }
    fn runtime(&self) -> Result<&Runtime> {
        self.runtime.as_ref().context("离线预览没有关联服务")
    }
    fn arm(&mut self, ctx: &ComponentContext<Self>) {
        let avatar = self.enrollment.loading_avatar();
        if avatar || self.enrollment.scanning() {
            let interval = if avatar { 80 } else { 300 };
            self.timer = Some(ctx.set_local_timeout(Duration::from_millis(interval), || {
                Action::Link(enroll::Event::Poll)
            }));
        } else if self.runtime.is_some()
            && (self.restart || (matches!(self.page, OVERVIEW | LOGS | VIRTUAL) && !self.paused))
        {
            self.timer = Some(ctx.set_local_timeout(Duration::from_secs(2), || Action::Tick));
        } else {
            self.timer = None;
        }
    }
    fn refresh(&mut self) -> Result<()> {
        let state_dir = self.config.as_ref().map(|c| c.state_dir.as_path());
        let backend_kind = self
            .config
            .as_ref()
            .map(|c| c.backend.clone())
            .unwrap_or_else(|| "codex".into());
        if let Some(rt) = &self.runtime {
            self.snap = rt.snapshot(state_dir);
            if self.restart && self.snap.pid.is_none() {
                self.restart = false;
                rt.start(&backend_kind)?;
                self.status = "已重新启动，等待各账号就绪".into();
                self.snap = rt.snapshot(state_dir);
            }
        }
        if self.page == LOGS {
            self.read_logs()?;
        }
        if matches!(self.page, OVERVIEW | VIRTUAL)
            && let Some(cfg) = self.config.as_ref()
        {
            self.bindings = State::load(cfg)?.bindings;
        }
        Ok(())
    }
    fn drive(&mut self, op: Operation, files: &Files) -> Result<()> {
        let backend_kind = self
            .config
            .as_ref()
            .map(|c| c.backend.clone())
            .unwrap_or_else(|| "codex".into());
        match op {
            Operation::Check => {
                self.status = self.runtime()?.check()?;
            }
            Operation::Start => {
                self.runtime()?.check()?;
                self.runtime()?.start(&backend_kind)?;
                self.status = "正在启动 2.0，等待各账号就绪".into();
            }
            Operation::Restart | Operation::Stop => {
                self.confirm = Some(op);
            }
            Operation::Cancel => self.confirm = None,
            Operation::Confirm => {
                let Some(next) = self.confirm.take() else {
                    return Ok(());
                };
                let restart = matches!(next, Operation::Restart);
                if restart {
                    if self.config_dirty() || self.draft.is_some() {
                        self.save_changes(files)?;
                    }
                    self.runtime()?.check()?;
                }
                self.runtime()?.stop()?;
                self.restart = restart;
                self.status = if restart {
                    "等待任务结束后重启，请保持面板打开"
                } else {
                    "已请求停止，正在等待任务结束"
                }
                .into();
            }
        }
        self.refresh()
    }
    fn change(&mut self, field: Field, text: String) {
        if !self.writable() {
            return;
        }
        let current_id = self.selected_id().unwrap_or_default().to_owned();
        let Some(settings) = &mut self.settings else {
            return;
        };
        let cfg = &mut settings.config;
        match field {
            Field::Backend => cfg.backend = text,
            Field::Model => cfg.model = text,
            Field::DefaultTier => {
                cfg.default_tier = text;
                cfg.reasoning_effort.clear();
            }
            Field::TierModel(tier) => {
                if let Some(preset) = cfg.model_tiers.get_mut(&tier) {
                    preset.model = text;
                }
            }
            Field::TierEffort(tier) => {
                if let Some(preset) = cfg.model_tiers.get_mut(&tier) {
                    preset.reasoning_effort = text;
                }
            }
            Field::Prefix => cfg.wechat.group_prefix = text,
            Field::Outlet => cfg.wechat.group_reply_to = text,
            Field::Label(contact_id) if self.editing_name => {
                if let Some(contact) = cfg.contact_mut(&contact_id) {
                    contact.name = text;
                }
            }
            Field::PreferSender(enabled) => cfg.wechat.prefer_group_sender = enabled,
            Field::WeChatAccount => cfg.wechat.account = text,
            Field::WeChatQr => cfg.wechat.qr_image = text,
            Field::WeComName => cfg.wecom.name = text,
            Field::VirtualEnabled(id, enabled) => {
                if let Some(vc) = cfg.virtual_channel_mut(&id) {
                    vc.session.enabled = enabled;
                    self.preview = false;
                }
            }
            Field::VirtualName(id) => {
                if let Some(vc) = cfg.virtual_channel_mut(&id) {
                    vc.name = text;
                }
            }
            Field::VirtualIcon(id) => {
                if let Some(vc) = cfg.virtual_channel_mut(&id) {
                    vc.icon = text;
                }
            }
            Field::VirtualCcTo(id) => {
                if let Some(vc) = cfg.virtual_channel_mut(&id) {
                    vc.cc_to = text;
                }
            }
            Field::VirtualTriggerKind(id) => {
                if let Some(vc) = cfg.virtual_channel_mut(&id) {
                    vc.trigger = match text.as_str() {
                        "daily" => TriggerConfig::Daily {
                            time: "21:00".into(),
                        },
                        "health" => TriggerConfig::Health {
                            interval_minutes: 30,
                            cooldown_minutes: 30,
                        },
                        _ => TriggerConfig::Manual,
                    };
                }
            }
            Field::VirtualDailyTime(id) => {
                if let Some(vc) = cfg.virtual_channel_mut(&id)
                    && let TriggerConfig::Daily { time } = &mut vc.trigger
                {
                    *time = text;
                }
            }
            Field::VirtualHealthInterval(id) => {
                if let Some(vc) = cfg.virtual_channel_mut(&id)
                    && let TriggerConfig::Health {
                        interval_minutes, ..
                    } = &mut vc.trigger
                    && let Ok(val) = text.trim().parse::<u32>()
                {
                    *interval_minutes = val;
                }
            }
            Field::VirtualHealthCooldown(id) => {
                if let Some(vc) = cfg.virtual_channel_mut(&id)
                    && let TriggerConfig::Health {
                        cooldown_minutes, ..
                    } = &mut vc.trigger
                    && let Ok(val) = text.trim().parse::<u32>()
                {
                    *cooldown_minutes = val;
                }
            }
            Field::PendingGroupId => {
                if let Some(index) = self.enrollment.pending
                    && let Some(slot) = settings.pending_channels.get_mut(index)
                {
                    let trimmed = text.trim().to_owned();
                    slot.edit.id = trimmed.clone();
                    if trimmed.is_empty() {
                        settings.channel_change = None;
                    } else {
                        settings.channel_change = Some(settings::ChannelChange::Add {
                            contact_id: slot.owner.clone(),
                            channel_id: trimmed,
                            pending: index,
                        });
                    }
                }
            }
            Field::BaseInstructions(id) if cfg.virtual_channel(&id).is_some() => {
                if let Some(vc) = cfg.virtual_channel_mut(&id) {
                    vc.session.base_instructions = text;
                }
            }
            other => {
                let (platform, item) = match self.enrollment.pending {
                    Some(i) => match settings.pending_channels.get_mut(i) {
                        Some(slot) => (slot.platform, &mut slot.edit),
                        None => return,
                    },
                    None => {
                        let Some((_, ch)) = cfg.channel(&current_id) else {
                            return;
                        };
                        let platform = ch.platform;
                        (platform, cfg.channel_mut(&current_id).unwrap())
                    }
                };
                match other {
                    Field::Reply(id) if id == item.id => item.reply_to = text,
                    Field::MaterialsTo(id) if id == item.id => item.merge_into = text,
                    Field::Merge(id, enabled) if id == item.id && !item.session.enabled => {
                        item.merge_enabled = enabled;
                    }
                    Field::Notifications(id, enabled)
                        if id == item.id && !platform.is_read_only() =>
                    {
                        item.notifications = enabled;
                    }
                    Field::BindCodex(id, enabled) if id == item.id => {
                        item.session.enabled = enabled;
                        self.preview = false;
                    }
                    Field::BaseInstructions(id) if id == item.id => {
                        item.session.base_instructions = text;
                    }
                    _ => return,
                }
            }
        }
        if self.config_dirty() {
            self.status.clear();
        }
    }
    fn save_changes(&mut self, files: &Files) -> Result<()> {
        let pending_only = self.pending_only();
        let pending = self.enrollment.pending;
        let prev_restart_key = self.config.as_ref().map(|c| {
            (
                c.backend.clone(),
                c.state_dir.clone(),
                c.working_directory.clone(),
                c.wechat.account.clone(),
            )
        });
        let channel = self
            .settings
            .as_ref()
            .and_then(|v| v.channel_change.as_ref())
            .and_then(|change| match change {
                settings::ChannelChange::Add { channel_id, .. } => Some(channel_id.clone()),
                settings::ChannelChange::Delete { channel_id, .. } => self
                    .contact()
                    .channels
                    .iter()
                    .find(|c| c.id != *channel_id)
                    .map(|c| c.id.clone()),
            });
        let key = self.selected.clone();
        if let Some(text) = &self.draft {
            let editor = self.editor.as_ref().context("未指定模板文件")?;
            editor.validate(&key, text)?;
            editor.check_unchanged()?;
        }
        if self.config_dirty() {
            self.settings
                .as_mut()
                .context("无法读取设置")?
                .save(files.templates.as_deref())?;
            self.saved = self.settings.clone();
        }
        if let Some(text) = &self.draft {
            self.editor
                .as_mut()
                .context("未指定模板文件")?
                .save(&key, text)?;
        }
        self.reload(files)?;
        if let Some(id) = channel {
            self.search.clear();
            self.selected = id;
            self.ensure_visible();
        }
        let needs_restart = prev_restart_key.is_some_and(|prev| {
            self.config.as_ref().is_some_and(|c| {
                (
                    c.backend.as_str(),
                    c.state_dir.as_path(),
                    c.working_directory.as_path(),
                    c.wechat.account.as_str(),
                ) != (
                    prev.0.as_str(),
                    prev.1.as_path(),
                    prev.2.as_path(),
                    prev.3.as_str(),
                )
            })
        });
        if pending_only {
            self.enrollment.pending = pending;
            self.status = "渠道草稿已保存".into();
        } else if self.running() {
            if needs_restart {
                self.status = "已保存（切换了后端、目录或微信账号，需重启 2.0 后生效）".into();
            } else if let (Some(rt), Some(cfg)) = (&self.runtime, &self.config) {
                rt.reload_config(&cfg.state_dir)?;
                self.status = "已保存并热更新，立即生效".into();
            } else {
                self.status = "已保存".into();
            }
        } else {
            self.status = "已保存".into();
        }
        Ok(())
    }
    fn load_models(&mut self) -> Result<()> {
        let backend_kind = self
            .settings
            .as_ref()
            .map(|s| s.config.backend.clone())
            .unwrap_or_else(|| "codex".into());
        let info = self.runtime()?.probe(&backend_kind)?;
        self.models = info.models;
        self.model_efforts = info.model_efforts;
        self.rate_limits = info.rate_limits;
        self.model_probed = true;
        Ok(())
    }
    fn ensure_visible(&mut self) {
        if self.page == 0 {
            self.selected = self.source_selection();
            return;
        }
        if self.page == VIRTUAL {
            self.selected = self.virtual_selection();
            return;
        }
        if (1..=4).contains(&self.page) {
            let hits = self.prompt_matches();
            if !hits.iter().any(|(p, k)| *p == self.page && k == &self.selected) {
                if let Some((page, key)) = hits.into_iter().next() {
                    self.page = page;
                    self.selected = key;
                } else {
                    self.selected.clear();
                }
            }
        }
    }
    fn apply(&mut self, action: Action, files: &Files) -> Result<()> {
        let dirty = self.draft.is_some() || self.config_dirty();
        match action {
            Action::CompactNavigation(compact) => self.compact_navigation = compact,
            Action::Page(page)
                if !dirty && page != self.page && self.confirm.is_none() && !self.restart =>
            {
                self.page = page;
                self.enrollment = Default::default();
                self.editing_name = false;
                self.confirm = None;
                self.paused = false;
                self.preview = false;
                self.selected.clear();
                self.search.clear();
                self.status.clear();
                self.refresh()?;
                if page == 0
                    && let Some(cfg) = &self.config
                {
                    let state = State::load(cfg)?;
                    self.bindings = state.bindings;
                    if self.avatars.is_empty() {
                        self.load_avatars();
                    }
                }
                self.ensure_visible();
                if page == CHANNELS {
                    self.wechat_online = desktop::wechat_client_online();
                }
                if page == MODEL
                    && !self.model_probed
                    && self.runtime.is_some()
                    && self
                        .settings
                        .as_ref()
                        .is_some_and(|s| s.config.backend == "codex")
                    && let Err(err) = self.load_models()
                {
                    self.model_probed = true;
                    self.status = format!("模型与额度查询失败 · {err:#}");
                }
            }
            Action::Search(query) if !dirty => {
                self.enrollment = Default::default();
                self.editing_name = false;
                self.search = query.to_string();
                self.ensure_visible();
                self.status.clear();
            }
            Action::Select(page, id)
                if !dirty
                    && (page == self.page
                        || ((1..=3).contains(&self.page) && (1..=3).contains(&page))) =>
            {
                let allowed = if (1..=4).contains(&page) {
                    self.prompt_matches().contains(&(page, id.clone()))
                } else if page == VIRTUAL {
                    self.visible_virtual_channels().contains(&id)
                } else {
                    self.visible_channels().contains(&id)
                        || (page == 0
                            && self.selected_id().is_some_and(|cur| {
                                self.settings
                                    .as_ref()
                                    .unwrap()
                                    .config
                                    .contacts
                                    .iter()
                                    .any(|c| c.channel(&id).is_some() && c.channel(cur).is_some())
                            }))
                };
                if allowed && (self.selected != id || self.page != page) {
                    self.page = page;
                    self.enrollment = Default::default();
                    self.selected = id;
                    if page == 0
                        && self
                            .settings
                            .as_ref()
                            .and_then(|s| s.config.contact(&self.selected))
                            .is_some_and(|c| c.channels.is_empty())
                    {
                        let first_pending = self.pending_for_contact().next().map(|(i, _)| i);
                        self.enrollment.pending = first_pending;
                    }
                    self.editing_name = false;
                    self.preview = false;
                    self.status.clear();
                }
            }
            Action::Edit(key, text) if (1..=4).contains(&self.page) && self.editor.is_some() => {
                if let Some((_, cur_key, saved)) = self.current_prompt()
                    && cur_key == key
                {
                    let value = text.replace("\r\n", "\n").replace('\r', "\n");
                    let is_pending_role = self.pending_role.as_deref() == Some(cur_key.as_str());
                    if is_pending_role || self.draft.as_deref().unwrap_or(&saved) != value {
                        self.draft = if is_pending_role || value != saved {
                            Some(value)
                        } else {
                            None
                        };
                        self.status.clear();
                    }
                }
            }
            Action::InsertVar(key, token)
                if (1..=3).contains(&self.page) && self.editor.is_some() =>
            {
                if let Some((_, cur_key, saved)) = self.current_prompt()
                    && cur_key == key
                {
                    let mut value = self.draft.clone().unwrap_or_else(|| saved.clone());
                    if token == "<message.split>" {
                        if !value.is_empty() && !value.ends_with('\n') {
                            value.push('\n');
                        }
                        value.push_str("<message.split>\n");
                    } else {
                        value.push_str(&token);
                    }
                    self.draft = (value != saved).then_some(value);
                    self.status.clear();
                }
            }
            Action::InsertBaseVar(id, token)
                if matches!(self.page, 0 | VIRTUAL) && self.writable() =>
            {
                let current_text = if let Some(vc) =
                    self.settings.as_ref().and_then(|s| s.config.virtual_channel(&id))
                {
                    Some(vc.session.base_instructions.clone())
                } else if let Some(pending) = self.pending() {
                    (pending.edit.id == id).then(|| pending.edit.session.base_instructions.clone())
                } else {
                    self.settings
                        .as_ref()
                        .and_then(|s| s.config.channel(&id))
                        .map(|(_, ch)| ch.session.base_instructions.clone())
                };
                if let Some(mut next) = current_text {
                    if !next.is_empty() && !next.ends_with('\n') {
                        next.push('\n');
                    }
                    next.push_str(&token);
                    self.change(Field::BaseInstructions(id), next);
                }
            }
            Action::Revert => {
                self.enrollment = Default::default();
                self.editing_name = false;
                self.draft = None;
                self.pending_role = None;
                self.settings = self.saved.clone();
                self.confirm = None;
                self.ensure_visible();
                self.status.clear();
            }
            Action::Save if dirty => self.save_changes(files)?,
            Action::ToggleJson if !dirty && self.page == 2 => {
                let editor = self.editor.as_mut().context("未指定独立模板文件")?;
                let flag = !editor.omit_empty_json();
                editor.save(bridge::templates::OMIT_EMPTY_JSON, &flag.to_string())?;
                self.reload(files)?;
                if self.running()
                    && let (Some(rt), Some(cfg)) = (&self.runtime, &self.config)
                {
                    let _ = rt.reload_config(&cfg.state_dir);
                }
                self.status = if flag {
                    "已开启全局空值省略"
                } else {
                    "已保留空字段和空数组"
                }
                .into();
            }
            Action::Reload if !dirty => {
                self.reload(files)?;
                self.refresh()?;
            }
            Action::RestoreDefault => {
                if let (Some(default), Some((_, _, saved))) =
                    (self.prompt_default(files), self.current_prompt())
                {
                    self.draft = (default != saved).then_some(default);
                    self.status.clear();
                }
            }
            Action::Change(f, s) => self.change(f, s),
            Action::LoadModels => {
                self.load_models()?;
                let quota = if self.rate_limits.is_some() {
                    "，已更新额度"
                } else {
                    ""
                };
                self.status = format!("已从本机 CLI 读取 {} 个模型{quota}", self.models.len());
            }
            Action::Preview => self.preview = !self.preview,
            Action::Link(event)
                if self.page == 0
                    && (!dirty || self.pending_only() || self.enrolling_new_contact())
                    && (self.writable()
                        || matches!(
                            event,
                            enroll::Event::Select(_) | enroll::Event::Pending(_)
                        )) =>
            {
                self.channel_event(event)?
            }
            Action::EditName if self.page == 0 && self.writable() => {
                self.editing_name = !self.editing_name;
            }
            Action::CopyId(what, id) => {
                clipboard::copy(&id)?;
                self.status = format!("已复制{what}");
            }
            Action::PickWeChatQr if self.writable() => {
                let state_dir = self
                    .config
                    .as_ref()
                    .map(|c| c.state_dir.clone())
                    .unwrap_or_default();
                if let Some(chosen) = desktop::pick_image_file(Some(&state_dir)) {
                    let value = desktop::qr_config_value(&chosen, &state_dir);
                    self.change(Field::WeChatQr, value);
                }
            }
            Action::CheckWeChat => {
                self.wechat_online = desktop::wechat_client_online();
                self.status = if self.wechat_online {
                    "已检测到本机微信客户端在线".into()
                } else {
                    "未检测到运行中的本机微信客户端".into()
                };
            }
            Action::Refresh | Action::Tick => self.refresh()?,
            Action::Pause => self.paused = !self.paused,
            Action::LogFile(i) => {
                self.log_index = i;
                self.read_logs()?;
            }
            Action::FilterErrors => self.errors_only = !self.errors_only,
            Action::Drive(op) => self.drive(op, files)?,
            Action::AddContact(kind) if self.writable() && !dirty => {
                let settings = self.settings.as_mut().context("无法读取设置")?;
                let prefix = if kind == ContactKind::Group {
                    "group"
                } else {
                    "person"
                };
                let mut n = 1usize;
                let contact_id = loop {
                    let cand = format!("{prefix}-{n}");
                    if settings.config.contact(&cand).is_none() {
                        break cand;
                    }
                    n += 1;
                };
                let base_name = if kind == ContactKind::Group {
                    "新群聊"
                } else {
                    "新联系人"
                };
                let name = if n == 1
                    && !settings.config.contacts.iter().any(|c| c.name == base_name)
                {
                    base_name.to_owned()
                } else {
                    format!("{base_name} {n}")
                };
                settings.config.contacts.push(Contact {
                    id: contact_id.clone(),
                    name,
                    kind,
                    channels: Vec::new(),
                });
                let platform = if kind == ContactKind::Group {
                    Platform::WeChat
                } else {
                    Platform::ILink
                };
                let mut edit = Channel::pending(platform, String::new());
                if kind == ContactKind::Group {
                    edit.session.enabled = true;
                    edit.merge_enabled = false;
                    edit.notifications = false;
                }
                settings.pending_channels.push(settings::PendingChannel {
                    owner: contact_id.clone(),
                    platform,
                    edit,
                });
                let slot = settings.pending_channels.len() - 1;
                self.page = 0;
                self.search.clear();
                self.selected = contact_id;
                self.enrollment = Default::default();
                self.enrollment.pending = Some(slot);
                self.editing_name = false;
                self.preview = false;
                self.status = if kind == ContactKind::Group {
                    "已新建群聊草稿，请填写微信群 ID 后保存".into()
                } else {
                    "已新建联系人草稿，可修改名称并扫码接入 iLink".into()
                };
            }
            Action::AddVirtualChannel if self.writable() && !dirty => {
                let settings = self.settings.as_mut().context("无法读取设置")?;
                let mut n = 1usize;
                let id = loop {
                    let cand = format!("virtual:custom-{n}");
                    if settings.config.virtual_channel(&cand).is_none() {
                        break cand;
                    }
                    n += 1;
                };
                let name = if n == 1
                    && !settings
                        .config
                        .virtual_channels
                        .iter()
                        .any(|v| v.name == "新虚拟会话")
                {
                    "新虚拟会话".to_owned()
                } else {
                    format!("新虚拟会话 {n}")
                };
                settings.config.virtual_channels.push(VirtualChannel {
                    id: id.clone(),
                    name,
                    icon: "🤖".into(),
                    trigger: TriggerConfig::Manual,
                    cc_to: String::new(),
                    session: SessionConfig {
                        enabled: true,
                        ..Default::default()
                    },
                });
                self.page = VIRTUAL;
                self.search.clear();
                self.selected = id;
                self.preview = false;
                self.status = "已新增虚拟会话，配置完成后点击保存".into();
            }
            Action::DeleteVirtualChannel(id) if self.writable() => {
                if matches!(id.as_str(), VIRTUAL_BRIEFING | VIRTUAL_SELF_OPS) {
                    bail!("内置虚拟会话不可删除，可将其停用");
                }
                let settings = self.settings.as_mut().context("无法读取设置")?;
                settings.config.virtual_channels.retain(|vc| vc.id != id);
                self.preview = false;
                self.ensure_visible();
                self.status = "已移除该虚拟会话，保存后生效".into();
            }
            Action::AddRole if self.editor.is_some() && !dirty => {
                let existing = self.role_entries();
                let mut n = 1usize;
                let key = loop {
                    let cand = format!("role.custom_{n}");
                    if !existing.iter().any(|(_, k)| k == &cand) {
                        break cand;
                    }
                    n += 1;
                };
                self.page = 4;
                self.search.clear();
                self.pending_role = Some(key.clone());
                self.selected = key.clone();
                self.draft = Some("你是一个专业的自定义助手角色。请在此编写角色说明。".into());
                self.status = format!("已新建预设角色 <{key}>，编辑完成后点击保存");
            }
            Action::DeleteRole(key) if self.editor.is_some() && !dirty => {
                if Roles::is_builtin(&key) {
                    bail!("内置预设角色不可删除");
                }
                self.editor
                    .as_mut()
                    .context("未指定独立模板文件")?
                    .remove(&key)?;
                if let Some(settings) = self.settings.as_mut()
                    && settings.config.roles.remove_custom(&key)
                {
                    settings.save(files.templates.as_deref())?;
                    self.saved = self.settings.clone();
                }
                self.reload(files)?;
                if self.running()
                    && let (Some(rt), Some(cfg)) = (&self.runtime, &self.config)
                {
                    let _ = rt.reload_config(&cfg.state_dir);
                }
                self.page = 4;
                self.ensure_visible();
                self.status = format!("已删除预设角色 <{key}>");
            }
            Action::TriggerVirtual(id) => {
                let state_dir = self
                    .config
                    .as_ref()
                    .context("未加载配置")?
                    .state_dir
                    .clone();
                self.runtime()?.trigger_virtual(&state_dir, &id)?;
                self.status = format!("已提交触发请求 · {id}，结果将在完成后刷新");
            }
            Action::ResetSession(id) => {
                let state_dir = self
                    .config
                    .as_ref()
                    .context("未加载配置")?
                    .state_dir
                    .clone();
                self.runtime()?.reset_session(&state_dir, &id)?;
                self.status = format!("已提交会话重置请求 · {id}");
            }
            Action::Open(path) => desktop::open_path(&path)?,
            _ => {}
        }
        Ok(())
    }
}

fn label(s: impl AsRef<str>) -> TextBlock {
    TextBlock::new()
        .text(s)
        .vertical_alignment(VerticalAlignment::Center)
}
fn title(text: impl AsRef<str>) -> TextBlock {
    label(text)
        .font_size(16.)
        .font_weight(FontWeight::SEMI_BOLD)
}
fn description(text: impl AsRef<str>) -> TextBlock {
    label(text)
        .font_size(12.)
        .opacity(0.74)
        .text_wrapping(TextWrapping::Wrap)
}
fn row() -> StackPanel {
    StackPanel::new()
        .orientation(Orientation::Horizontal)
        .spacing(6.0)
}
fn action(name: &str, context: &ViewContext<Panel>, message: Action) -> Button {
    Button::new()
        .content(name.to_owned())
        .on_click(context.message(message))
}
fn icon_button(icon: Symbol, name: &str, ctx: &ViewContext<Panel>, message: Action) -> Button {
    Button::new()
        .content(SymbolIcon::new().symbol(icon))
        .style(ButtonStyle::Subtle)
        .automation_name(name)
        .on_click(ctx.message(message))
}
impl Component for Panel {
    type Input = Files;
    type Message = Action;

    fn create(files: &Files, context: &ComponentContext<Self>) -> Self {
        let mut ui = Self::default();
        if let Err(err) = ui.reload(files) {
            ui.status = format!("无法读取文件 · {err:#}");
        }
        if let Some(dir) = files.runtime.as_deref() {
            ui.page = OVERVIEW;
            match Runtime::load(dir) {
                Ok(rt) => {
                    let state_dir = ui.config.as_ref().map(|c| c.state_dir.as_path());
                    ui.snap = rt.snapshot(state_dir);
                    if let Some(cfg) = &ui.config {
                        ui.wechat_nickname = desktop::wechat_sdk_nickname(
                            &rt.python,
                            &cfg.state_dir,
                            &cfg.wechat.account,
                        );
                        let owner = desktop::wechat_owner_wxid(&cfg.wechat.account);
                        ui.wechat_avatar = (!owner.is_empty())
                            .then(|| avatars::contact(&rt.python, &cfg.state_dir, &owner))
                            .flatten();
                    }
                    ui.runtime = Some(rt);
                }
                Err(e) => ui.status = format!("服务状态不可用 · {e:#}"),
            }
            ui.arm(context);
        }
        ui
    }

    fn update(&mut self, message: Action, context: &ComponentContext<Self>) {
        if let Err(e) = self.apply(message, context.input()) {
            self.status = format!("{e:#}");
        }
        self.arm(context);
    }

    fn view(&self, _files: &Files, ctx: &mut ViewContext<Self>) -> View {
        let dirty = self.config_dirty() || self.draft.is_some();
        let caption = if dirty {
            "DX 助理 · Bridge 2.0 管理面板 · 未保存修改"
        } else {
            "DX 助理 · Bridge 2.0 管理面板"
        };
        ctx.window_title(caption);
        if self.editing_name {
            let field = self.name_input.clone();
            ctx.use_effect("edit-name", self.selected.clone(), move || {
                let _ = field.request_focus();
                None
            });
        }
        ctx.window_visuals(
            WindowVisuals::new()
                .backdrop(SystemBackdrop::Mica)
                .client_size(1120., 720.),
        );
        ctx.on_window_size(
            ctx.callback(|size: WindowSize| Action::CompactNavigation(size.width < 840.)),
        );
        let title_bar = TitleBar::new()
            .icon(Icon::image_data(EncodedImage::from_static(include_bytes!(
                "../../../agent_bridge/assets/manager-tray.png"
            ))))
            .title(caption);
        let heading = if matches!(self.page, 0 | VIRTUAL) {
            format!("联系人与会话  ›  {}", PAGES[self.page])
        } else if (1..=4).contains(&self.page) {
            format!("消息与提示词  ›  {}", PAGES[self.page])
        } else {
            PAGES[self.page].to_owned()
        };
        let content: View = if self.config.is_none() {
            StackPanel::new()
                .spacing(18.)
                .children((
                    label(&self.status).text_wrapping(TextWrapping::Wrap),
                    action("重新加载", ctx, Action::Reload),
                ))
                .into()
        } else {
            match self.page {
                OVERVIEW => self.overview(ctx),
                CHANNELS => self.channels(ctx),
                MODEL => self.model_page(ctx),
                VIRTUAL => self.virtual_channels_page(ctx),
                LOGS => self.logs(ctx),
                0 => self.sources(ctx),
                _ => self.prompts(ctx),
            }
        };
        let head = Grid::new().columns([FILL, AUTO]).children((
            label(heading)
                .font_weight(FontWeight::SEMI_BOLD)
                .font_size(28.),
            Border::new()
                .grid_column(1)
                .vertical_alignment(VerticalAlignment::Center)
                .content(self.toolbar(ctx)),
        ));
        let body = Grid::new()
            .rows([AUTO, FILL, AUTO])
            .row_spacing(16.)
            .children((
                head,
                Border::new().grid_row(1).content(content),
                Border::new().grid_row(2).content(self.footer(ctx)),
            ));
        let surface = Border::new()
            .background(ThemeBrush::SolidBackground)
            .padding(Thickness::new(24., 4., 24., 16.))
            .content(body);
        Grid::new()
            .rows([AUTO, FILL])
            .children((
                title_bar,
                self.navigation(ctx)
                    .grid_row(1)
                    .margin(Thickness::new(0., 12., 0., 0.))
                    .content(surface),
            ))
            .into()
    }
}

fn main() -> Result<()> {
    let files = Files::parse()?;
    App::run_component::<Panel>(files).map_err(|e| anyhow::anyhow!("{e}"))
}

#[cfg(test)]
#[path = "bridge-ui/tests.rs"]
mod tests;
