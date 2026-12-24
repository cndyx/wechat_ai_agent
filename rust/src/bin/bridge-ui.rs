#![windows_subsystem = "windows"]
//! The live panel manages one explicitly selected 2.0 directory. Preview stays offline.
#[path = "bridge-ui/avatars.rs"]
mod avatars;
#[path = "bridge-ui/clipboard.rs"]
mod clipboard;
#[path = "bridge-ui/directory.rs"]
mod directory;
#[path = "bridge-ui/enroll.rs"]
mod enroll;
#[path = "bridge-ui/model.rs"]
mod model;
#[path = "bridge-ui/pages.rs"]
mod pages;
#[path = "bridge-ui/prompts.rs"]
mod prompts;
#[path = "bridge-ui/runtime.rs"]
mod runtime;
#[path = "bridge-ui/settings.rs"]
mod settings;
use anyhow::{Context, Result, bail};
use bridge::{
    config::{Config, SourceKind},
    state::State,
};
use bridge::{
    editor::Editor,
    panel_data::{Row, View as Data},
};
use model::{Channel, ChannelType, Contact, SessionSettings};
use runtime::{Runtime, Snapshot};
use settings::Settings;
use std::{env, path::PathBuf, rc::Rc};
use std::{path::Path, time::Duration};
use windows_reactor::*;

const PAGES: [&str; 9] = [
    "来源与会话",
    "对话",
    "提示词",
    "菜单",
    "模型与角色",
    "运行概览",
    "渠道接入",
    "每日简报",
    "运行日志",
];
const OVERVIEW: usize = 5;
const CHANNELS: usize = 6;
const BRIEFING: usize = 7;
const LOGS: usize = 8;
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
                config: dir.join("bridge2.yaml"),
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
    Reload,
    Revert,
    Save,
    ToggleJson,
    RestoreDefault,
    Preview,
    EditName,
    Link(enroll::Event),
    CopyId(String, String),
    Change(Field, String),
    LoadModels,
    Tick,
    Refresh,
    FilterErrors,
    Pause,
    LogFile(usize),
    Drive(Operation),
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
    Model,
    Prefix,
    Outlet,
    PreferSender(bool),
    Recipient(String),
    Schedule,
    Label(String),
    Reply(String),
    MaterialsTo(String),
    Merge(String, bool),
    Notifications(String, bool),
    BindCodex(String, bool),
    Role(String),
    BaseInstructions(String),
}

#[derive(Default)]
struct Panel {
    compact_navigation: bool,
    enrollment: enroll::Enrollment,
    editing_name: bool,
    name_input: ElementRef<TextBox>,
    avatars: std::collections::HashMap<usize, EncodedImage>,
    data: Data,
    editor: Option<Editor>,
    page: usize,
    selected: usize,
    search: String,
    draft: Option<String>,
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
        let data = Data::build(&cfg, &state)?;
        let settings = Settings::load(&files.config)?;
        let id = self
            .current()
            .map(|r| r.cells[1].clone())
            .unwrap_or_default();
        self.enrollment = Default::default();
        self.editing_name = false;
        self.selected = data.selection(self.page, &id).unwrap_or(0);
        if self.page == 0 && id.is_empty() {
            self.selected = usize::MAX;
        }
        self.data = data;
        self.bindings = state.bindings;
        self.config = Some(cfg);
        self.avatars.clear();
        if self.page == 0 {
            self.load_avatars();
        }
        self.saved = Some(settings.clone());
        self.settings = Some(settings);
        self.draft = None;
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
            if a.channel_change.is_none() && a.pending_channels != b.pending_channels && a.contacts == b.contacts && a.briefing == b.briefing)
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
            && (self.restart || (matches!(self.page, OVERVIEW | LOGS) && !self.paused))
        {
            self.timer = Some(ctx.set_local_timeout(Duration::from_secs(2), || Action::Tick));
        } else {
            self.timer = None;
        }
    }
    fn refresh(&mut self) -> Result<()> {
        if let Some(rt) = &self.runtime {
            self.snap = rt.snapshot();
            if self.restart && self.snap.pid.is_none() {
                self.restart = false;
                rt.start()?;
                self.status = "已重新启动，等待各账号就绪".into();
                self.snap = rt.snapshot();
            }
        }
        if self.page == LOGS {
            self.read_logs()?;
        }
        if self.page == OVERVIEW
            && let Some(cfg) = self.config.as_ref()
        {
            self.bindings = State::load(cfg)?.bindings;
        }
        Ok(())
    }
    fn drive(&mut self, op: Operation, files: &Files) -> Result<()> {
        match op {
            Operation::Check => {
                self.status = self.runtime()?.check()?;
            }
            Operation::Start => {
                self.runtime()?.check()?;
                self.runtime()?.start()?;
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
        let Some(config) = &mut self.settings else {
            return;
        };
        match field {
            Field::Model => config.model = text,
            Field::Prefix => config.prefix = text,
            Field::Outlet => config.group_reply_to = text,
            Field::Schedule => config.briefing_time = text,
            Field::Label(id) if self.editing_name => {
                if let Some(contact) = config
                    .contacts
                    .iter_mut()
                    .find(|c| c.contains(self.selected))
                    && contact
                        .channels
                        .iter()
                        .any(|c| c.index == self.selected && c.channel_id == id)
                {
                    contact.name = text;
                }
            }
            Field::PreferSender(enabled) => config.prefer_group_sender = enabled,
            Field::Recipient(key) => {
                if let Some(i) = config.recipients.iter().position(|id| id == &key) {
                    config.recipients.remove(i);
                } else {
                    config.recipients.push(key)
                }
            }
            Field::Role(id) if id == bridge::config::BRIEFING => {
                if let Some(brief) = &mut config.briefing {
                    brief.role = text;
                }
            }
            Field::BaseInstructions(id) if id == bridge::config::BRIEFING => {
                if let Some(brief) = &mut config.briefing {
                    brief.base_instructions = text;
                }
            }
            other => {
                let item = match self.enrollment.pending {
                    Some(i) => config.pending_channels.get_mut(i).map(|p| &mut p.edit),
                    None => config.channel_mut(self.selected),
                };
                let Some(item) = item else {
                    return;
                };
                match other {
                    Field::Reply(id) if id == item.channel_id => item.reply_target = text,
                    Field::MaterialsTo(id) if id == item.channel_id => item.merge_target = text,
                    Field::Merge(id, enabled) if id == item.channel_id && !item.session.enabled => {
                        item.merge_enabled = enabled;
                    }
                    Field::Notifications(id, enabled)
                        if id == item.channel_id
                            && !item.channel_type.read_only(self.config.as_ref().unwrap()) =>
                    {
                        item.notifications_enabled = enabled;
                    }
                    Field::BindCodex(id, enabled) if id == item.channel_id => {
                        item.session.enabled = enabled;
                        self.preview = false;
                    }
                    Field::Role(id) if id == item.channel_id => item.session.role = text,
                    Field::BaseInstructions(id) if id == item.channel_id => {
                        item.session.base_instructions = text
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
        let channel = self
            .settings
            .as_ref()
            .and_then(|v| v.channel_change.as_ref())
            .and_then(|change| match change {
                settings::ChannelChange::Add { id, .. } => Some(id.clone()),
                settings::ChannelChange::Delete(index) => self
                    .contact()
                    .channels
                    .iter()
                    .find(|c| c.index != *index)
                    .map(|c| c.channel_id.clone()),
            });
        let key = self
            .current()
            .map(|r| r.cells[1].clone())
            .unwrap_or_default();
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
            self.selected = self.data.selection(0, &id).unwrap_or(0);
        }
        if pending_only {
            self.enrollment.pending = pending;
            self.status = "渠道设置已保存".into();
        } else {
            self.status = "已保存，重启 2.0 后生效".into();
        }
        Ok(())
    }
    fn load_models(&mut self) -> Result<()> {
        self.models = self.runtime()?.models()?;
        Ok(())
    }
    fn current(&self) -> Option<&Row> {
        self.data.page(self.page).get(self.selected)
    }
    fn visible(&self) -> Vec<usize> {
        let term = self.search.trim().to_lowercase();
        self.data
            .page(self.page)
            .iter()
            .enumerate()
            .filter_map(|(i, r)| {
                (term.is_empty()
                    || r.cells.iter().any(|v| v.to_lowercase().contains(&term))
                    || (self.page != 0 && r.detail.to_lowercase().contains(&term)))
                .then_some(i)
            })
            .collect()
    }
    fn ensure_visible(&mut self) {
        if self.page == 0 {
            self.selected = self.source_selection();
            return;
        }
        let visible = self.visible();
        if (1..=3).contains(&self.page) && !self.search.trim().is_empty() {
            let hits = self.prompt_matches();
            if !hits.contains(&(self.page, self.selected)) {
                (self.page, self.selected) =
                    hits.first().copied().unwrap_or((self.page, usize::MAX));
            }
        } else if !visible.contains(&self.selected) {
            self.selected = visible.first().copied().unwrap_or(usize::MAX);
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
                self.selected = 0;
                self.search.clear();
                self.status.clear();
                self.refresh()?;
                if page == 0
                    && let Some(cfg) = &self.config
                {
                    let state = State::load(cfg)?;
                    self.data = Data::build(cfg, &state)?;
                    self.bindings = state.bindings;
                    self.selected = usize::MAX;
                    self.selected = self.source_selection();
                    if self.avatars.is_empty() {
                        self.load_avatars();
                    }
                }
                if page == 4 && self.models.is_empty() && self.runtime.is_some() {
                    self.load_models()?;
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
                if let Some(i) = self.data.page(page).iter().position(|r| r.cells[1] == id)
                    && (if (1..=4).contains(&page) {
                        self.prompt_matches().contains(&(page, i))
                    } else {
                        self.visible().contains(&i)
                            || (page == 0
                                && self
                                    .settings
                                    .as_ref()
                                    .unwrap()
                                    .contacts
                                    .iter()
                                    .any(|c| c.contains(i) && c.contains(self.selected)))
                    })
                    && (self.selected != i || self.page != page)
                {
                    self.page = page;
                    self.enrollment = Default::default();
                    self.selected = i;
                    self.editing_name = false;
                    self.preview = false;
                    self.status.clear();
                }
            }
            Action::Edit(key, text) if (1..=4).contains(&self.page) && self.editor.is_some() => {
                if let Some(row) = self.current()
                    && row.cells[1] == key
                {
                    let value = text.replace("\r\n", "\n").replace('\r', "\n");
                    if self.draft.as_deref().unwrap_or(&row.detail) != value {
                        self.draft = (value != row.detail).then_some(value);
                        self.status.clear();
                    }
                }
            }
            Action::Revert => {
                self.enrollment = Default::default();
                self.editing_name = false;
                self.draft = None;
                self.settings = self.saved.clone();
                self.confirm = None;
                self.status.clear();
            }
            Action::Save if dirty => self.save_changes(files)?,
            Action::ToggleJson if !dirty && self.page == 2 => {
                let editor = self.editor.as_mut().context("未指定独立模板文件")?;
                let flag = !editor.omit_empty_json();
                editor.save(bridge::templates::OMIT_EMPTY_JSON, &flag.to_string())?;
                self.reload(files)?;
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
                if let (Some(default), Some(row)) = (self.prompt_default(files), self.current()) {
                    self.draft = (default != row.detail).then_some(default);
                    self.status.clear();
                }
            }
            Action::Change(f, s) => self.change(f, s),
            Action::LoadModels => {
                self.load_models()?;
                self.status = format!("已从本机 CLI 读取 {} 个模型", self.models.len());
            }
            Action::Preview => self.preview = !self.preview,
            Action::Link(event)
                if self.page == 0
                    && (!dirty || self.pending_only())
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
            Action::Refresh | Action::Tick => self.refresh()?,
            Action::Pause => self.paused = !self.paused,
            Action::LogFile(i) => {
                self.log_index = i;
                self.read_logs()?;
            }
            Action::FilterErrors => self.errors_only = !self.errors_only,
            Action::Drive(op) => self.drive(op, files)?,
            Action::Open(path) => {
                if !path.exists() {
                    bail!("路径不存在 · {}", path.display());
                }
                let app = if path.is_dir() {
                    "explorer.exe"
                } else {
                    "notepad.exe"
                };
                std::process::Command::new(app).arg(path).spawn()?;
            }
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
                    ui.snap = rt.snapshot();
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
            ctx.use_effect("edit-name", self.selected, move || {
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
        let heading = if (1..=3).contains(&self.page) {
            format!("提示词与消息  ›  {}", PAGES[self.page])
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
                BRIEFING => self.briefing(ctx),
                LOGS => self.logs(ctx),
                0 => self.sources(ctx),
                4 => {
                    let editor = self.prompts(ctx);
                    Grid::new()
                        .rows([AUTO, FILL])
                        .row_spacing(13.)
                        .children((
                            self.models_bar(ctx),
                            Border::new().grid_row(1).content(editor),
                        ))
                        .into()
                }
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
mod tests {
    use super::*;
    use bridge::templates::DEFAULTS;
    use std::fs;

    fn indices(c: &Contact) -> Vec<usize> {
        c.channels.iter().map(|channel| channel.index).collect()
    }

    fn preview() -> Result<(tempfile::TempDir, Files, Panel)> {
        let dir = tempfile::tempdir()?;
        let config = dir.path().join("demo.yaml");
        let templates = dir.path().join("templates.yaml");
        fs::write(&config, include_str!("../../tests/fixtures/demo.yaml"))?;
        fs::write(&templates, DEFAULTS)?;
        let files = Files {
            config,
            runtime: None,
            templates: Some(templates),
        };
        let mut panel = Panel::default();
        panel.reload(&files)?;
        Ok((dir, files, panel))
    }

    #[test]
    fn contact_membership_depends_on_binding_not_names_or_reply_destinations() -> Result<()> {
        let (_dir, _, panel) = preview()?;
        let mut cfg = panel.config.unwrap();
        let sources = &mut cfg.sources;
        let mut second = sources[0].clone();
        second.id = "wxid_second".into();
        sources.push(second.clone());
        second.id = "wxid_unbound".into();
        second.materials_to.clear();
        sources.push(second);
        sources[2].label = sources[1].label.clone();
        sources[5].reply_to = sources[1].id.clone();
        let entries = Contact::from_config(&cfg);
        assert_eq!(indices(&entries[0]), [1, 0, 7]);
        assert_eq!(entries[0].name, "甲");
        assert_eq!(indices(&entries[1]), [2]);
        assert_eq!(entries[1].name, "甲");
        assert_eq!(indices(&entries[2]), [3]);
        assert_eq!(indices(&entries[3]), [8]);
        assert_eq!(indices(&entries[4]), [4]);
        assert_eq!(indices(&entries[5]), [5]);
        assert!(entries[4].is_group && entries[5].is_group);
        assert_eq!(entries.len(), 6);
        Ok(())
    }

    #[test]
    fn private_and_group_contacts_use_separate_channel_lists_in_preview() -> Result<()> {
        use enroll::Event;
        let (_dir, files, mut panel) = preview()?;
        let mut yaml = fs::read_to_string(&files.config)?;
        for id in ["ilink:demo:peer", "10001@chatroom", "wecom:group:ops"] {
            yaml = yaml.replace(
                &format!("id: {id}"),
                &format!("id: {id}\n    person_id: shared"),
            );
        }
        fs::write(&files.config, yaml)?;
        panel.reload(&files)?;
        assert_eq!(indices(panel.contact()), [1, 0]);
        panel.apply(Action::Link(Event::Select(0)), &files)?;
        assert_eq!(panel.selected, 0);
        panel.apply(Action::Select(0, "10001@chatroom".into()), &files)?;
        assert!(panel.contact().is_group);
        assert_eq!(indices(panel.contact()), [4, 5]);
        panel.apply(Action::Link(Event::Select(4)), &files)?;
        assert_eq!(panel.current().unwrap().cells[1], "wecom:group:ops");
        panel.apply(Action::Link(Event::Select(1)), &files)?;
        panel.apply(Action::Link(Event::Delete), &files)?;
        assert_eq!(panel.selected, 4);
        assert!(!panel.config_dirty());
        Ok(())
    }

    #[test]
    fn access_mode_and_merge_visibility_follow_the_channel_configuration() -> Result<()> {
        let (_dir, files, mut p) = editable_panel()?;
        let wx = "wxid_fixture_peer";
        p.apply(Action::Select(0, wx.into()), &files)?;
        let cfg = p.config.as_ref().unwrap();
        let settings = p.settings.as_ref().unwrap();
        for i in [0, 5] {
            let kind = settings.channel(i).unwrap().channel_type;
            assert_eq!(kind, ChannelType::WeChatBot);
            assert!(kind.read_only(cfg));
        }
        assert!(!ChannelType::ILink.read_only(cfg));
        assert!(!settings.channel(5).unwrap().show_merge(true));
        p.change(Field::Notifications(wx.into(), true), String::new());
        assert!(!p.config_dirty());
        for enabled in [true, false] {
            p.change(Field::BindCodex(wx.into(), enabled), String::new());
            p.apply(Action::Save, &files)?;
            let channel = p.settings.as_ref().unwrap().channel(0).unwrap();
            assert_eq!(channel.show_merge(false), !enabled);
            assert!(channel.merge_enabled);
            assert_eq!(channel.merge_target, "ilink:demo:peer");
            assert!(channel.reply_target.is_empty());
        }
        Ok(())
    }

    #[test]
    fn a_new_independent_chat_does_not_display_the_merge_targets_binding() -> Result<()> {
        let (dir, files, mut panel) = editable_panel()?;
        fs::create_dir_all(dir.path().join("state"))?;
        fs::write(
            dir.path().join("state/sessions.json"),
            r#"{"account":"wxid_fixture_host","sessions":{"ilink:demo:peer":"native-ilink"}}"#,
        )?;
        panel.reload(&files)?;
        let id = "wxid_fixture_peer";
        panel.apply(Action::Select(0, id.into()), &files)?;
        panel.change(Field::BindCodex(id.into(), true), String::new());
        let channel = panel
            .settings
            .as_ref()
            .unwrap()
            .channel(panel.selected)
            .unwrap();
        assert!(channel.session.enabled);
        assert_eq!(panel.bindings[&channel.merge_target], "native-ilink");
        assert!(!panel.bindings.contains_key(&channel.channel_id));
        Ok(())
    }

    #[test]
    fn group_destinations_keep_existing_selections_and_disambiguate_names() -> Result<()> {
        let (_dir, _, mut p) = preview()?;
        let settings = p.settings.as_mut().unwrap();
        settings.contacts[1].name = settings.contacts[0].name.clone();
        let target = settings.group_reply_to.clone();
        let choices = p.outlets(&[&target]);
        assert_eq!(choices.len(), 3);
        assert_ne!(choices[0].1, choices[1].1);
        assert_eq!(choices[2].0, "wecom:group:ops");
        assert_eq!(p.outlets(&[]).len(), 2);
        Ok(())
    }

    #[test]
    fn briefing_edits_are_separate_from_contact_settings() -> Result<()> {
        let (_dir, files, mut p) = editable_panel()?;
        let id = bridge::config::BRIEFING;
        let contacts = p.settings.as_ref().unwrap().contacts.clone();
        p.apply(Action::Search("每日简报".into()), &files)?;
        assert_eq!(p.current().unwrap().cells[1], id);
        p.change(Field::BaseInstructions(id.into()), "只生成当天简报".into());
        let preview = p.prompt_preview()?;
        assert_eq!(preview, "只生成当天简报");
        p.apply(Action::Save, &files)?;
        assert_eq!(p.prompt_preview()?, preview);
        assert!(contacts == p.settings.as_ref().unwrap().contacts);
        Ok(())
    }

    #[test]
    fn search_and_switch_channels_keep_the_matching_contact() -> Result<()> {
        let (_dir, files, mut panel) = preview()?;
        assert_eq!(panel.selected, 1);
        panel.apply(Action::Search("wxid_fixture_peer".into()), &files)?;
        assert_eq!(panel.selected, 0);
        panel.apply(Action::Select(0, "ilink:demo:peer".into()), &files)?;
        assert_eq!(panel.selected, 1);
        panel.apply(Action::Select(0, "ilink:other:peer".into()), &files)?;
        assert_eq!(panel.selected, 1);
        panel.apply(Action::Search("ilink:demo:peer".into()), &files)?;
        assert_eq!(panel.selected, 1);
        panel.apply(Action::Search("no matches".into()), &files)?;
        assert!(panel.current().is_none());
        panel.apply(Action::Search("".into()), &files)?;
        assert_eq!(panel.selected, 1);
        Ok(())
    }

    #[test]
    fn redirect_never_moves_a_source_to_another_person() -> Result<()> {
        let (dir, mut files, mut panel) = preview()?;
        let path = dir.path().join("bridge2.yaml");
        fs::copy(&files.config, &path)?;
        files.config = path;
        panel.reload(&files)?;
        panel.apply(Action::Select(0, "wxid_fixture_peer".into()), &files)?;
        panel
            .settings
            .as_mut()
            .unwrap()
            .channel_mut(0)
            .unwrap()
            .merge_target = "ilink:other:peer".into();
        assert_eq!(
            indices(&panel.settings.as_ref().unwrap().contacts[0]),
            [1, 0]
        );
        panel.apply(Action::Select(0, "ilink:demo:peer".into()), &files)?;
        assert_eq!(panel.selected, 0);
        assert!(panel.apply(Action::Save, &files).is_err());
        assert_eq!(
            indices(&panel.settings.as_ref().unwrap().contacts[0]),
            [1, 0]
        );
        assert_eq!(indices(&panel.settings.as_ref().unwrap().contacts[1]), [2]);
        assert_eq!(panel.current().unwrap().cells[1], "wxid_fixture_peer");
        Ok(())
    }

    fn editable_panel() -> Result<(tempfile::TempDir, Files, Panel)> {
        let (dir, mut files, mut panel) = preview()?;
        let path = dir.path().join("bridge2.yaml");
        fs::copy(&files.config, &path)?;
        files.config = path;
        panel.reload(&files)?;
        let exe = env::current_exe()?;
        fs::write(
            dir.path().join("runtime.json"),
            serde_json::to_vec(&serde_json::json!({"cli":exe, "python":exe, "listener":exe}))?,
        )?;
        panel.runtime = Some(Runtime::load(dir.path())?);
        Ok((dir, files, panel))
    }

    #[test]
    fn merge_and_notifications_save_independently_of_chat_and_binding() -> Result<()> {
        let (_dir, files, mut panel) = editable_panel()?;
        let wx = "wxid_fixture_peer";
        let link = "ilink:demo:peer";
        for enabled in [false, true] {
            panel.apply(Action::Select(0, wx.into()), &files)?;
            panel.apply(
                Action::Change(Field::Merge(wx.into(), enabled), String::new()),
                &files,
            )?;
            panel.apply(Action::Save, &files)?;
            panel.apply(Action::Select(0, link.into()), &files)?;
            panel.apply(
                Action::Change(Field::Notifications(link.into(), enabled), String::new()),
                &files,
            )?;
            panel.apply(Action::Save, &files)?;
            let cfg = panel.config.as_ref().unwrap();
            let personal = cfg.source(wx).unwrap();
            let ilink = cfg.source(link).unwrap();
            assert_eq!(personal.merges_materials(), enabled);
            assert_eq!(personal.materials_to, link);
            assert!(!personal.uses_codex() && !personal.allows_notifications());
            assert!(ilink.uses_codex());
            assert_eq!(ilink.allows_notifications(), enabled);
            assert_eq!(panel.contact().channels.len(), 2);
        }
        Ok(())
    }

    #[test]
    fn enrolled_channels_cannot_be_replaced() -> Result<()> {
        let (_dir, files, mut p) = editable_panel()?;
        for id in ["ilink:demo:peer", "wxid_fixture_peer"] {
            p.apply(Action::Select(0, id.into()), &files)?;
            assert!(p.stage_channel(id.into()).is_err());
            assert!(p.stage_channel("wxid_replacement".into()).is_err());
            assert!(!p.config_dirty());
        }
        Ok(())
    }

    #[test]
    fn pending_channels_survive_reload_but_never_become_live_sources_without_an_id() -> Result<()> {
        use enroll::Event;
        let (_dir, files, mut p) = editable_panel()?;
        let count = p.config.as_ref().unwrap().sources.len();
        p.apply(Action::Link(Event::Add(ChannelType::WeChatBot)), &files)?;
        let slot = p.pending().unwrap();
        assert!(slot.edit.channel_id.is_empty() && !slot.edit.session.enabled);
        assert_eq!(slot.edit.merge_target, "ilink:demo:peer");
        assert!(slot.edit.reply_target.is_empty() && !p.enrollment.active());
        p.apply(Action::Link(Event::Add(ChannelType::ILink)), &files)?;
        assert!(p.pending().unwrap().edit.session.enabled);
        assert!(!p.enrollment.scanning());
        p.apply(
            Action::Change(Field::Role(String::new()), "general".into()),
            &files,
        )?;
        p.apply(Action::Link(Event::Pending(0)), &files)?;
        assert_eq!(
            p.pending().unwrap().edit.channel_type,
            ChannelType::WeChatBot
        );
        p.apply(Action::Save, &files)?;
        p.apply(Action::Reload, &files)?;
        assert_eq!(p.config.as_ref().unwrap().sources.len(), count);
        assert_eq!(p.pending_for_contact().count(), 2);
        p.apply(Action::Select(0, "ilink:other:peer".into()), &files)?;
        assert_eq!(p.pending_for_contact().count(), 0);
        p.apply(Action::Link(Event::Pending(0)), &files)?;
        assert!(p.pending().is_none());
        p.apply(Action::Select(0, "ilink:demo:peer".into()), &files)?;
        p.apply(Action::Link(Event::Pending(1)), &files)?;
        p.stage_channel("ilink:second:peer".into())?;
        p.apply(Action::Save, &files)?;
        let cfg = p.config.as_ref().unwrap();
        assert_eq!(cfg.sources.len(), count + 1);
        assert_eq!(cfg.source("ilink:second:peer").unwrap().role, "general");
        assert_eq!(p.pending_for_contact().count(), 1);
        p.apply(Action::Link(Event::Pending(0)), &files)?;
        p.apply(Action::Link(Event::Delete), &files)?;
        p.apply(Action::Save, &files)?;
        assert_eq!(p.pending_for_contact().count(), 0);
        assert_eq!(p.config.as_ref().unwrap().sources.len(), count + 1);
        Ok(())
    }

    #[test]
    fn add_a_channel_and_route_only_within_the_selected_person() -> Result<()> {
        use enroll::Event;
        let (_dir, files, mut p) = editable_panel()?;
        let second = "ilink:second:peer";
        let wx = "wxid_fixture_peer";
        p.apply(Action::Link(Event::Add(ChannelType::ILink)), &files)?;
        assert_eq!(p.pending().unwrap().edit.channel_type, ChannelType::ILink);
        p.apply(Action::Link(Event::Delete), &files)?;
        assert!(!p.enrollment.active() && !p.config_dirty());
        p.apply(Action::Link(Event::Add(ChannelType::ILink)), &files)?;
        p.stage_channel(second.into())?;
        p.apply(Action::Save, &files)?;
        assert_eq!(p.current().unwrap().cells[1], second);
        assert!(
            p.config
                .as_ref()
                .unwrap()
                .source(second)
                .unwrap()
                .uses_codex()
        );
        p.apply(Action::Link(Event::Select(0)), &files)?;
        assert_eq!(
            p.contact()
                .material_targets()
                .into_iter()
                .map(|v| v.0)
                .collect::<Vec<_>>(),
            ["ilink:demo:peer", second]
        );
        p.apply(
            Action::Change(Field::MaterialsTo(wx.into()), second.into()),
            &files,
        )?;
        p.apply(Action::Save, &files)?;
        assert_eq!(
            p.config.as_ref().unwrap().source(wx).unwrap().materials_to,
            second
        );
        p.apply(Action::Select(0, second.into()), &files)?;
        let before = fs::read(&files.config)?;
        p.apply(Action::Link(Event::Delete), &files)?;
        assert!(p.apply(Action::Save, &files).is_err());
        assert_eq!(before, fs::read(&files.config)?);
        p.apply(Action::Revert, &files)?;
        assert!(!p.config_dirty());
        Ok(())
    }

    #[test]
    fn reply_selection_excludes_self_read_only_channels_and_other_contacts() -> Result<()> {
        let (_dir, files, mut p) = editable_panel()?;
        let first = "ilink:demo:peer";
        let second = "ilink:extra:peer";
        assert!(
            p.contact()
                .reply_targets(p.config.as_ref().unwrap(), first)
                .is_empty()
        );
        p.apply(Action::Link(enroll::Event::Add(ChannelType::ILink)), &files)?;
        p.stage_channel(second.into())?;
        p.apply(Action::Save, &files)?;
        let choices = p
            .contact()
            .reply_targets(p.config.as_ref().unwrap(), second);
        assert_eq!(choices.len(), 1);
        assert_eq!(choices[0].0, first);
        for target in [first, second] {
            p.change(Field::Reply(second.into()), target.into());
            p.apply(Action::Save, &files)?;
            let ch = p.settings.as_ref().unwrap().channel(p.selected).unwrap();
            assert_eq!(ch.channel_id, second);
            assert_eq!(ch.reply_target, target);
            assert_eq!(
                p.config
                    .as_ref()
                    .unwrap()
                    .source("wxid_fixture_peer")
                    .unwrap()
                    .materials_to,
                first
            );
        }
        Ok(())
    }

    #[test]
    fn chat_channels_save_the_codex_switch_without_changing_delivery() -> Result<()> {
        let (_dir, files, mut panel) = editable_panel()?;
        for id in [
            "ilink:demo:peer",
            "wxid_fixture_peer",
            "wecom:operator",
            "wecom:group:ops",
            "10001@chatroom",
        ] {
            panel.apply(Action::Select(0, id.into()), &files)?;
            let before = panel.config.as_ref().unwrap().source(id).unwrap().clone();
            panel.apply(
                Action::Change(
                    Field::BindCodex(id.into(), !before.uses_codex()),
                    String::new(),
                ),
                &files,
            )?;
            panel.apply(Action::Save, &files)?;
            let saved = panel.config.as_ref().unwrap().source(id).unwrap();
            assert_ne!(saved.uses_codex(), before.uses_codex(), "{id}");
            assert_eq!(saved.reply_to, before.reply_to);
            assert_eq!(saved.materials_to, before.materials_to);
        }
        Ok(())
    }

    #[test]
    fn deleting_wechat_is_the_only_removal_step_and_preserves_ilink() -> Result<()> {
        use enroll::Event;
        let (_dir, files, mut p) = editable_panel()?;
        let wx = "wxid_fixture_peer";
        let id = "ilink:demo:peer";
        p.apply(Action::Link(Event::Select(0)), &files)?;
        assert!(!p.config.as_ref().unwrap().source(wx).unwrap().uses_codex());
        p.apply(
            Action::Change(Field::BindCodex(wx.into(), true), String::new()),
            &files,
        )?;
        p.apply(Action::Save, &files)?;
        assert!(p.config.as_ref().unwrap().source(wx).unwrap().uses_codex());
        p.apply(Action::Link(Event::Delete), &files)?;
        p.apply(Action::Save, &files)?;
        assert!(p.config.as_ref().unwrap().source(wx).is_none());
        assert_eq!(p.current().unwrap().cells[1], id);
        assert_eq!(p.contact().channels.len(), 1);
        p.apply(Action::Link(Event::Add(ChannelType::WeChatBot)), &files)?;
        p.stage_channel(wx.into())?;
        p.apply(Action::Save, &files)?;
        let added = p.config.as_ref().unwrap().source(wx).unwrap();
        assert_eq!(added.materials_to, id);
        assert!(!added.uses_codex());
        assert_eq!(p.current().unwrap().cells[1], wx);
        assert_eq!(p.contact().channels.len(), 2);
        Ok(())
    }

    #[test]
    fn name_editor_saves_one_person_across_bound_chats() -> Result<()> {
        let (_dir, files, mut panel) = editable_panel()?;
        let wx = "wxid_fixture_peer";
        panel.apply(Action::Select(0, wx.into()), &files)?;
        panel.apply(Action::EditName, &files)?;
        panel.apply(
            Action::Change(Field::Label(wx.into()), "新姓名".into()),
            &files,
        )?;
        panel.apply(Action::EditName, &files)?;
        assert!(panel.config_dirty());
        panel.apply(Action::Save, &files)?;
        let cfg = panel.config.as_ref().unwrap();
        assert_eq!(cfg.source(wx).unwrap().label, "新姓名");
        assert_eq!(cfg.source(wx).unwrap().materials_to, "ilink:demo:peer");
        assert_eq!(cfg.source("ilink:demo:peer").unwrap().label, "新姓名 iLink");
        assert_eq!(cfg.source("ilink:other:peer").unwrap().label, "乙 iLink");
        assert_eq!(panel.contact().name, "新姓名");
        assert!(!panel.editing_name);
        Ok(())
    }

    #[test]
    fn source_preview_matches_saved_instructions_and_follows_the_selected_role() -> Result<()> {
        let (_dir, files, mut panel) = editable_panel()?;
        let id = "ilink:demo:peer";
        let text = "先核对材料。\n<session.base_instructions>\n只报告差异。";
        panel.apply(
            Action::Change(Field::Role(id.into()), "group".into()),
            &files,
        )?;
        panel.apply(
            Action::Change(Field::BaseInstructions(id.into()), text.into()),
            &files,
        )?;
        let preview = panel.prompt_preview()?;
        assert!(preview.starts_with("先核对材料。\n"));
        assert!(preview.ends_with("\n只报告差异。"));
        assert!(preview.contains("群聊普通消息只作背景"));
        assert!(!preview.contains(bridge::config::BASE_REF));
        panel.apply(Action::Save, &files)?;
        assert_eq!(panel.prompt_preview()?, preview);
        panel.apply(Action::Select(0, "wxid_fixture_peer".into()), &files)?;
        assert_eq!(panel.prompt_preview()?, preview);
        panel.apply(Action::Select(0, id.into()), &files)?;
        assert_eq!(
            panel
                .settings
                .as_ref()
                .unwrap()
                .channel(panel.selected)
                .unwrap()
                .session
                .base_instructions,
            text
        );
        let replacement = "仅在这个来源生效。\n";
        panel.apply(
            Action::Change(Field::BaseInstructions(id.into()), replacement.into()),
            &files,
        )?;
        assert_eq!(panel.prompt_preview()?, replacement);
        panel.apply(Action::Save, &files)?;
        assert_eq!(panel.prompt_preview()?, replacement);
        Ok(())
    }

    #[test]
    fn nested_navigation_keeps_drafts_and_cross_group_search() -> Result<()> {
        let (_dir, files, mut panel) = editable_panel()?;
        panel.apply(Action::Page(1), &files)?;
        panel.apply(Action::Search("role.effective".into()), &files)?;
        assert_eq!(panel.page, 2);
        assert_eq!(panel.current().unwrap().cells[1], "base_instructions");
        panel.apply(
            Action::Edit("base_instructions".into(), "草稿".into()),
            &files,
        )?;
        panel.apply(Action::Page(3), &files)?;
        assert_eq!(panel.page, 2);
        assert_eq!(panel.draft.as_deref(), Some("草稿"));
        panel.apply(Action::Revert, &files)?;
        panel.apply(Action::Page(3), &files)?;
        assert_eq!(panel.page, 3);
        assert!(panel.search.is_empty());
        assert_eq!(panel.current().unwrap().cells[1], "command_help");
        Ok(())
    }

    #[test]
    fn group_sender_switch_uses_the_reported_state_and_can_revert() -> Result<()> {
        let (_dir, files, mut panel) = editable_panel()?;
        panel.apply(Action::Page(CHANNELS), &files)?;
        let initial = panel.settings.as_ref().unwrap().prefer_group_sender;
        let toggle = |enabled| Action::Change(Field::PreferSender(enabled), String::new());
        panel.apply(toggle(initial), &files)?;
        assert!(!panel.config_dirty());
        panel.apply(toggle(!initial), &files)?;
        panel.apply(toggle(!initial), &files)?;
        assert!(panel.config_dirty());
        panel.apply(Action::Revert, &files)?;
        assert_eq!(
            panel.settings.as_ref().unwrap().prefer_group_sender,
            initial
        );
        assert!(!panel.config_dirty());
        Ok(())
    }

    #[test]
    fn model_and_role_saved_or_reverted_together() -> Result<()> {
        let (dir, mut files, mut panel) = preview()?;
        let path = dir.path().join("bridge2.yaml");
        fs::copy(&files.config, &path)?;
        files.config = path;
        panel.reload(&files)?;
        panel.apply(Action::Page(4), &files)?;
        for op in [Action::Revert, Action::Save] {
            panel.settings.as_mut().unwrap().model = "test-model".into();
            panel.apply(Action::Edit("role.private".into(), "新角色".into()), &files)?;
            panel.apply(op, &files)?;
            assert!(!panel.config_dirty());
            assert!(panel.draft.is_none());
        }
        let loaded = Config::load_with_templates(&files.config, files.templates.as_deref())?;
        assert_eq!(loaded.model, "test-model");
        assert_eq!(loaded.private_instructions, "新角色");
        Ok(())
    }

    #[test]
    fn unsupported_editor_syntax_keeps_source_rows_and_runtime_templates() -> Result<()> {
        let (_dir, files, mut panel) = preview()?;
        let count = panel.data.rows.len();
        fs::write(
            files.templates.as_ref().unwrap(),
            "usage_ilink: '一行\n\n  下一行'\n",
        )?;
        assert!(panel.reload(&files).is_err());
        assert!(panel.editor.is_none());
        assert_eq!(panel.data.rows.len(), count);
        assert_eq!(panel.data.groups[0][0].detail, "一行\n下一行");
        Ok(())
    }

    #[test]
    fn json_switch_is_shared_and_leaves_the_template_text_unchanged() -> Result<()> {
        let (_dir, files, mut panel) = preview()?;
        panel.apply(Action::Page(2), &files)?;
        panel.apply(Action::ToggleJson, &files)?;
        assert!(!panel.editor.as_ref().unwrap().omit_empty_json());
        let saved = fs::read_to_string(files.templates.as_ref().unwrap())?;
        assert!(saved.starts_with(DEFAULTS));
        assert!(saved.ends_with("omit_empty_json: false\n"));
        panel.apply(Action::ToggleJson, &files)?;
        assert!(panel.editor.as_ref().unwrap().omit_empty_json());
        Ok(())
    }

    #[test]
    fn search_then_edit_one_role_and_preview_the_bound_session() -> Result<()> {
        let (_dir, files, mut panel) = preview()?;
        let before = fs::read(&files.config)?;
        panel.apply(Action::Search("ilink:demo:peer".into()), &files)?;
        let n = panel.visible().len();
        assert!(n >= 2 && n < panel.data.rows.len());
        panel.apply(Action::Page(4), &files)?;
        panel.apply(
            Action::Edit("role.private".into(), "核验图纸。\r\n处理变更。".into()),
            &files,
        )?;
        panel.apply(Action::Page(0), &files)?;
        assert_eq!(panel.page, 4);
        panel.apply(Action::Save, &files)?;
        assert_eq!(panel.draft, None);
        panel.apply(Action::Page(0), &files)?;
        for id in ["wxid_fixture_peer", "ilink:demo:peer"] {
            panel.apply(Action::Select(0, id.into()), &files)?;
            assert!(
                panel
                    .current()
                    .unwrap()
                    .detail
                    .contains("核验图纸。\n处理变更。")
            );
        }
        assert_eq!(before, fs::read(&files.config)?);
        Ok(())
    }

    #[test]
    fn bad_variable_keeps_draft_and_revert_preserves_file() -> Result<()> {
        let (_dir, files, mut panel) = preview()?;
        panel.apply(Action::Page(2), &files)?;
        panel.apply(Action::Search("material.content".into()), &files)?;
        assert_eq!(panel.current().unwrap().cells[1], "material");
        panel.apply(
            Action::Edit("material".into(), "<request.content>".into()),
            &files,
        )?;
        assert!(panel.apply(Action::Save, &files).is_err());
        assert_eq!(panel.draft.as_deref(), Some("<request.content>"));
        panel.apply(Action::Revert, &files)?;
        assert!(panel.draft.is_none());
        assert_eq!(fs::read_to_string(files.templates.unwrap())?, DEFAULTS);
        Ok(())
    }

    #[test]
    fn readonly_config_and_stale_control_events_cannot_change_other_rows() -> Result<()> {
        let (_dir, mut files, mut panel) = preview()?;
        panel.apply(Action::Page(1), &files)?;
        panel.apply(Action::Select(1, "cc_message".into()), &files)?;
        panel.apply(Action::Edit("usage_ilink".into(), "旧内容".into()), &files)?;
        assert!(panel.draft.is_none());
        files.templates = None;
        panel.apply(Action::Reload, &files)?;
        assert_eq!(panel.current().unwrap().cells[1], "cc_message");
        panel.apply(Action::Edit("cc_message".into(), "修改".into()), &files)?;
        assert!(panel.draft.is_none());
        Ok(())
    }
}
