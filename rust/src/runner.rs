//! Main-line Bridge 2.0 runtime: iLink multi-account pollers, read-only personal
//! WeChat listener, unified Codex/OpenCode backend dispatch, and virtual channel scheduler.
use crate::{
    agents::{AgentEvent, AgentRequest},
    backend::{BackendClient, TurnHandle},
    config::Config,
    delivery::{ImageDedup, Kind, Receipt, Status},
    ilink::{self, Client},
    message::{Message, MessageItem},
    model::{Platform, VirtualChannel},
    prompt,
    scheduler::{self, ControlRequest, Scheduler},
    service::{Effect, Service},
    session::SteerResult,
    state::State,
    templates::{OutboundPart, Templates},
    wechat,
};
use anyhow::{Context, Result, bail, ensure};
use serde_json::json;
use std::{
    collections::{BTreeMap, BTreeSet, VecDeque},
    fmt,
    fs::{self, File},
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, TryRecvError},
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const TURN_TIMEOUT: Duration = Duration::from_secs(600);
const RECONNECT_BACKOFF: Duration = Duration::from_secs(30);

#[cfg(windows)]
mod ctrlc {
    use std::sync::atomic::{AtomicBool, Ordering};
    use windows_sys::Win32::System::Console::{
        CTRL_BREAK_EVENT, CTRL_C_EVENT, CTRL_CLOSE_EVENT, SetConsoleCtrlHandler,
    };

    static STOP: AtomicBool = AtomicBool::new(false);

    unsafe extern "system" fn handler(ctrl_type: u32) -> i32 {
        if matches!(
            ctrl_type,
            CTRL_C_EVENT | CTRL_BREAK_EVENT | CTRL_CLOSE_EVENT
        ) {
            STOP.store(true, Ordering::Release);
            1
        } else {
            0
        }
    }

    pub struct Guard(bool);

    impl Guard {
        pub fn install(enable: bool) -> Self {
            if enable {
                STOP.store(false, Ordering::Release);
                unsafe {
                    SetConsoleCtrlHandler(Some(handler), 1);
                }
            }
            Self(enable)
        }
    }

    impl Drop for Guard {
        fn drop(&mut self) {
            if self.0 {
                unsafe {
                    SetConsoleCtrlHandler(Some(handler), 0);
                }
                STOP.store(false, Ordering::Release);
            }
        }
    }

    pub fn triggered() -> bool {
        STOP.load(Ordering::Acquire)
    }
}

#[cfg(not(windows))]
mod ctrlc {
    pub struct Guard;
    impl Guard {
        pub fn install(_enable: bool) -> Self {
            Self
        }
    }
    pub fn triggered() -> bool {
        false
    }
}

#[derive(Clone, Debug, Default)]
pub struct RunOptions {
    /// Exit cleanly once initial work completes (used by tests and one-shot runs).
    pub once: bool,
    /// Restrict Codex CLI to `sandbox_mode="workspace-write"` rooted at `working_directory`.
    pub sandbox_workspace: bool,
    /// Optional runtime directory checked for `stop.request` in addition to `state_dir`.
    pub stop_dir: Option<PathBuf>,
    /// Optional virtual channel runs to trigger immediately on startup `(virtual_id, reason)`.
    pub initial_virtual: Vec<(String, String)>,
    /// Skip starting iLink pollers and WeChat listener (used for one-shot virtual triggers).
    pub virtual_only: bool,
}

#[derive(Clone, Debug, PartialEq)]
pub struct PreflightReport {
    pub backend: String,
    pub ilink_accounts: usize,
    pub wechat_sources: usize,
    pub virtual_channels: usize,
    pub bindings: usize,
}

impl fmt::Display for PreflightReport {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "预检通过 · 后端 {} · {} 个 iLink 账号 · {} 个个人微信入口 · {} 个启用虚拟会话 · {} 个已绑定会话",
            self.backend,
            self.ilink_accounts,
            self.wechat_sources,
            self.virtual_channels,
            self.bindings
        )
    }
}

/// Acquire the single-writer runtime lock at `<state_dir>/relay.lock`.
pub fn lock_state(state_dir: &Path) -> Result<File> {
    fs::create_dir_all(state_dir).context("无法创建状态目录")?;
    let path = state_dir.join("relay.lock");
    ensure!(!path.is_symlink(), "运行锁文件不能是符号链接");
    let lock = File::options()
        .create(true)
        .truncate(false)
        .write(true)
        .open(&path)
        .with_context(|| format!("无法打开运行锁 · {}", path.display()))?;
    lock.try_lock()
        .context("已有另一个 Bridge 实例正在运行或修改配置，请先停止它")?;
    Ok(lock)
}

pub fn is_state_locked(state_dir: &Path) -> bool {
    let path = state_dir.join("relay.lock");
    let Ok(file) = File::options().write(true).open(path) else {
        return false;
    };
    file.try_lock().is_err()
}

struct ActiveTurn {
    run_id: u64,
    target: String,
    turn: TurnHandle,
    token: String,
    started: Instant,
    _typing: Option<ilink::TypingGuard>,
}

struct ActiveVirtual {
    turn: TurnHandle,
    started: Instant,
    trigger_kind: String,
}

struct Chat {
    thread: Option<String>,
    active: Option<ActiveTurn>,
    waiting: VecDeque<String>,
    reminder: String,
    received: BTreeSet<PathBuf>,
}

impl Chat {
    fn new() -> Self {
        Self {
            thread: None,
            active: None,
            waiting: VecDeque::new(),
            reminder: String::new(),
            received: BTreeSet::new(),
        }
    }

    fn remember(&mut self, msg: &Message) {
        for item in &msg.items {
            let path = match item {
                MessageItem::Image { path, .. } | MessageItem::File { path, .. } => path,
                _ => continue,
            };
            if let Ok(path) = Path::new(path).canonicalize()
                && path.is_file()
            {
                self.received.insert(path);
            }
        }
    }
}

struct Poller {
    source_id: String,
    events: Receiver<Result<Vec<(Message, String)>>>,
    ack: mpsc::Sender<()>,
    stop: Arc<AtomicBool>,
    handled: bool,
    failed: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct FileStamp {
    modified: Option<SystemTime>,
    len: u64,
}

fn file_stamp(path: &Path) -> Option<FileStamp> {
    let meta = fs::metadata(path).ok()?;
    Some(FileStamp {
        modified: meta.modified().ok(),
        len: meta.len(),
    })
}

struct WeChatBridge {
    listener: wechat::Listener,
    pending: Vec<Message>,
}

pub struct Runner {
    _lock: File,
    config_path: PathBuf,
    templates_path: Option<PathBuf>,
    config_stamp: Option<FileStamp>,
    templates_stamp: Option<FileStamp>,
    workspace_root: PathBuf,
    state_root: PathBuf,
    service: Service,
    scheduler: Scheduler,
    clients: BTreeMap<String, Client>,
    chats: BTreeMap<String, Chat>,
    virtual_threads: BTreeMap<String, String>,
    virtual_active: BTreeMap<String, ActiveVirtual>,
    contexts: BTreeMap<String, String>,
    wechat_cmd: Option<(PathBuf, PathBuf)>,
    wechat_active_key: (String, Vec<String>),
    wechat: Option<WeChatBridge>,
    uploads: Vec<JoinHandle<bool>>,
    anomalies: Vec<String>,
    failed: bool,
}

fn now_unix() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

type VerifiedILink = (String, String, ilink::Login);

fn validate_ilink_accounts(cfg: &Config, require_cursors: bool) -> Result<Vec<VerifiedILink>> {
    let mut verified = Vec::new();
    for (contact, ch) in cfg.all_channels() {
        if ch.platform != Platform::ILink {
            continue;
        }
        let account = ch.ilink_account().context("iLink 入口 ID 格式无效")?;
        let dir = cfg.state_dir.join("ilink/accounts").join(account);
        let login = ilink::load_login(&dir)
            .with_context(|| format!("缺少或无法解密 {} 的 iLink 登录 ({account})", contact.name))?;
        ensure!(
            ilink::account_id(&login.ilink_bot_id) == account
                && format!("ilink:{account}:{}", login.ilink_user_id) == ch.id,
            "iLink 登录身份与配置入口不匹配 · {}",
            ch.id
        );
        let cursor_path = dir.join("cursor.json");
        if cursor_path.exists() {
            let saved: serde_json::Value = serde_json::from_slice(&fs::read(&cursor_path)?)
                .with_context(|| format!("iLink 进度文件损坏 · {}", cursor_path.display()))?;
            ensure!(
                saved["bot_id"] == login.ilink_bot_id && saved["cursor"].is_string(),
                "iLink 进度文件与账号不匹配 · {}",
                ch.id
            );
        } else if require_cursors {
            bail!("{} 缺少已初始化的 iLink 读取进度 (cursor.json)", contact.name);
        }
        verified.push((ch.id.clone(), account.to_owned(), login));
    }
    Ok(verified)
}

fn validate_config_and_service(
    config_path: &Path,
    templates_path: Option<&Path>,
    require_cursors: bool,
) -> Result<(Service, Vec<VerifiedILink>, PreflightReport)> {
    let cfg = Config::load_with_templates(config_path, templates_path)?;
    ensure!(
        cfg.working_directory.is_dir(),
        "工作目录不存在 · {}",
        cfg.working_directory.display()
    );
    let state = State::load(&cfg)?;
    let accounts = validate_ilink_accounts(&cfg, require_cursors)?;
    let service = Service::new(cfg, state)?;

    let mut wechat_sources = 0usize;
    for (contact, ch) in service.config.all_channels() {
        if ch.platform == Platform::WeChat {
            wechat_sources += 1;
        }
        if service.config.owns_session(contact, ch) {
            prompt::build_base_instructions(&service.config, &ch.id, &service.templates)?;
        }
    }
    let mut virtual_channels = 0usize;
    for vc in &service.config.virtual_channels {
        if vc.session.enabled {
            virtual_channels += 1;
            prompt::build_base_instructions(&service.config, &vc.id, &service.templates)?;
        }
    }
    let report = PreflightReport {
        backend: service.config.backend.clone(),
        ilink_accounts: accounts.len(),
        wechat_sources,
        virtual_channels,
        bindings: service.state.bindings.len(),
    };
    Ok((service, accounts, report))
}

impl Runner {
    /// Read-only validation of config, templates, DPAPI logins, cursors, and prompts.
    pub fn preflight(config_path: &Path, templates_path: Option<&Path>) -> Result<PreflightReport> {
        let (_, _, report) = validate_config_and_service(config_path, templates_path, false)?;
        Ok(report)
    }

    /// Open a main-line runtime, acquiring `<state_dir>/relay.lock` exclusively.
    pub fn open(config_path: &Path, templates_path: Option<&Path>) -> Result<Self> {
        let (service, accounts, _) = validate_config_and_service(config_path, templates_path, false)?;
        let lock = lock_state(&service.config.state_dir)?;
        let config_path = std::path::absolute(config_path)?.canonicalize()?;
        let templates_path = templates_path
            .map(|p| std::path::absolute(p).map(|a| a.canonicalize().unwrap_or(a)))
            .transpose()?;
        let config_stamp = file_stamp(&config_path);
        let templates_stamp = templates_path.as_deref().and_then(file_stamp);
        let workspace_root = service.config.working_directory.canonicalize()?;
        let state_root = service.config.state_dir.canonicalize()?;

        let mut clients = BTreeMap::new();
        for (source_id, account, login) in accounts {
            let dir = service.config.state_dir.join("ilink/accounts").join(&account);
            clients.insert(source_id, Client::new(&account, login, &dir)?);
        }

        let mut chats = BTreeMap::new();
        for (contact, ch) in service.config.all_channels() {
            if service.config.owns_session(contact, ch) {
                chats.insert(ch.id.clone(), Chat::new());
            }
        }

        let scheduler = Scheduler::load(&service.config.state_dir)?;

        Ok(Self {
            _lock: lock,
            config_path,
            templates_path,
            config_stamp,
            templates_stamp,
            workspace_root,
            state_root,
            service,
            scheduler,
            clients,
            chats,
            virtual_threads: BTreeMap::new(),
            virtual_active: BTreeMap::new(),
            contexts: BTreeMap::new(),
            wechat_cmd: None,
            wechat_active_key: (String::new(), Vec::new()),
            wechat: None,
            uploads: Vec::new(),
            anomalies: Vec::new(),
            failed: false,
        })
    }

    pub fn config(&self) -> &Config {
        &self.service.config
    }

    fn active_wechat_key(cfg: &Config, clients: &BTreeMap<String, Client>) -> (String, Vec<String>) {
        let mut sources: Vec<String> = cfg
            .all_channels()
            .filter(|(contact, ch)| {
                if ch.platform != Platform::WeChat {
                    return false;
                }
                if contact.is_group() {
                    let target = if ch.reply_to.is_empty() {
                        cfg.wechat.group_reply_to.as_str()
                    } else {
                        ch.reply_to.as_str()
                    };
                    ch.session.enabled && clients.contains_key(target)
                } else {
                    ch.session.enabled
                        || (ch.merge_enabled && clients.contains_key(&ch.merge_into))
                }
            })
            .map(|(_, ch)| ch.id.clone())
            .collect();
        sources.sort();
        (cfg.wechat.account.clone(), sources)
    }

    /// Enable the read-only personal WeChat Python listener if any WeChat channel is active.
    pub fn enable_wechat(&mut self, python: &Path, script: &Path) -> Result<()> {
        self.wechat_cmd = Some((python.to_owned(), script.to_owned()));
        let key = Self::active_wechat_key(&self.service.config, &self.clients);
        if key.1.is_empty() {
            self.wechat_active_key = key;
            return Ok(());
        }
        if let Some(listener) = wechat::Listener::start(python, script, &self.service.config)? {
            self.wechat = Some(WeChatBridge {
                listener,
                pending: Vec::new(),
            });
            self.wechat_active_key = key;
        }
        Ok(())
    }

    fn spawn_poller(source_id: &str, client: &Client, once: bool) -> Poller {
        let mut poller_client = client.clone();
        let (tx, rx) = mpsc::channel();
        let (ack_tx, ack_rx) = mpsc::channel();
        let stop = Arc::new(AtomicBool::new(false));
        let stop_flag = Arc::clone(&stop);
        let id = source_id.to_owned();
        thread::spawn(move || {
            let mut reconnect_reported = false;
            while !stop_flag.load(Ordering::Acquire) {
                match poller_client.poll() {
                    Ok(batch) => {
                        if stop_flag.load(Ordering::Acquire) {
                            return;
                        }
                        reconnect_reported = false;
                        if let Err(err) = poller_client.commit() {
                            let _ = tx.send(Err(err));
                            return;
                        }
                        if tx.send(Ok(batch)).is_err() || ack_rx.recv().is_err() {
                            return;
                        }
                    }
                    Err(err) => {
                        if stop_flag.load(Ordering::Acquire) {
                            return;
                        }
                        let msg = err.to_string();
                        if once || msg.contains("getupdates") || msg.contains("ret=") {
                            let _ = tx.send(Err(err));
                            return;
                        }
                        if !reconnect_reported {
                            eprintln!("iLink 网络异常，将在 30 秒后重连 · {id} · {msg}");
                            reconnect_reported = true;
                        }
                        thread::sleep(RECONNECT_BACKOFF);
                    }
                }
            }
        });
        Poller {
            source_id: source_id.to_owned(),
            events: rx,
            ack: ack_tx,
            stop,
            handled: false,
            failed: false,
        }
    }

    fn files_changed(&self) -> bool {
        let cfg_now = file_stamp(&self.config_path);
        let tpl_now = self.templates_path.as_deref().and_then(file_stamp);
        cfg_now != self.config_stamp || tpl_now != self.templates_stamp
    }

    /// Transactionally reload `bridge.yaml` and optional `templates.yaml` without dropping active turns.
    fn reload_config(&mut self, pollers: &mut Vec<Poller>, opts: &RunOptions) -> Result<()> {
        let cfg_stamp = file_stamp(&self.config_path);
        let tpl_stamp = self.templates_path.as_deref().and_then(file_stamp);
        let new_cfg =
            Config::load_with_templates(&self.config_path, self.templates_path.as_deref())?;
        ensure!(
            new_cfg.backend == self.service.config.backend,
            "模型后端已从 {} 变更为 {}，需重启 Bridge 2.0 后生效",
            self.service.config.backend,
            new_cfg.backend
        );
        ensure!(
            new_cfg.working_directory.is_dir()
                && new_cfg.working_directory.canonicalize()? == self.workspace_root,
            "working_directory 已变更，需重启 Bridge 2.0 后生效"
        );
        ensure!(
            new_cfg.state_dir.canonicalize()? == self.state_root,
            "state_dir 已变更，需重启 Bridge 2.0 后生效"
        );
        if new_cfg.wechat.is_configured()
            && self.service.config.wechat.is_configured()
            && new_cfg.wechat.account != self.service.config.wechat.account
        {
            bail!("个人微信账号目录已变更，需重启 Bridge 2.0 后生效");
        }

        let new_templates = Templates::new(&new_cfg.templates)?;
        for (contact, ch) in new_cfg.all_channels() {
            if new_cfg.owns_session(contact, ch) {
                prompt::build_base_instructions(&new_cfg, &ch.id, &new_templates)?;
            }
        }
        for vc in &new_cfg.virtual_channels {
            if vc.session.enabled {
                prompt::build_base_instructions(&new_cfg, &vc.id, &new_templates)?;
            }
        }

        let verified_ilink = validate_ilink_accounts(&new_cfg, false)?;
        let new_ilink_ids: BTreeSet<String> = verified_ilink
            .iter()
            .map(|(source_id, _, _)| source_id.clone())
            .collect();
        let mut added_clients = Vec::new();
        for (source_id, account, login) in verified_ilink {
            if !self.clients.contains_key(&source_id) {
                let dir = new_cfg.state_dir.join("ilink/accounts").join(&account);
                added_clients.push((source_id, Client::new(&account, login, &dir)?));
            }
        }

        // All validations succeeded — apply atomically.
        self.service.config = new_cfg;
        self.service.templates = new_templates;
        self.service.state.reconcile_config(&self.service.config);
        self.config_stamp = cfg_stamp;
        self.templates_stamp = tpl_stamp;

        // Reconcile chats: add newly active session owners, remove idle ones no longer active.
        let mut active_owners = BTreeSet::new();
        for (contact, ch) in self.service.config.all_channels() {
            if self.service.config.owns_session(contact, ch) {
                active_owners.insert(ch.id.clone());
                self.chats.entry(ch.id.clone()).or_insert_with(Chat::new);
            }
        }
        self.chats
            .retain(|id, chat| active_owners.contains(id) || chat.active.is_some());

        // Reconcile iLink clients and pollers.
        self.clients.retain(|id, _| new_ilink_ids.contains(id));
        pollers.retain(|p| {
            let keep = new_ilink_ids.contains(&p.source_id);
            if !keep {
                p.stop.store(true, Ordering::Release);
            }
            keep
        });
        for (source_id, client) in added_clients {
            if !opts.virtual_only {
                pollers.push(Self::spawn_poller(&source_id, &client, opts.once));
            }
            self.clients.insert(source_id, client);
        }

        // Reconcile personal WeChat listener if active sources changed.
        let next_wx_key = Self::active_wechat_key(&self.service.config, &self.clients);
        if next_wx_key != self.wechat_active_key {
            self.wechat = None;
            self.wechat_active_key = next_wx_key.clone();
            if !next_wx_key.1.is_empty()
                && let Some((python, script)) = self.wechat_cmd.clone()
            {
                match wechat::Listener::start(&python, &script, &self.service.config) {
                    Ok(Some(listener)) => {
                        self.wechat = Some(WeChatBridge {
                            listener,
                            pending: Vec::new(),
                        });
                        eprintln!("个人微信只读监听已热更新就绪");
                    }
                    Ok(None) => {}
                    Err(err) => {
                        let note = format!("个人微信监听热更新失败 · {err:#}");
                        eprintln!("{note}");
                        self.record_anomaly(note);
                    }
                }
            } else if next_wx_key.1.is_empty() {
                eprintln!("个人微信只读监听已按配置停用");
            }
        }

        let enabled_virtual = self
            .service
            .config
            .virtual_channels
            .iter()
            .filter(|vc| vc.session.enabled)
            .count();
        eprintln!(
            "配置已热更新 · {} 个 iLink 账号 · {} 个启用虚拟会话 · {} 条模板",
            self.clients.len(),
            enabled_virtual,
            self.service.templates.len()
        );
        Ok(())
    }

    /// Connect to the configured backend executable (`codex` or `opencode`) and run.
    pub fn start(self, executable: &Path, opts: RunOptions) -> Result<()> {
        let sandbox = opts
            .sandbox_workspace
            .then_some(self.service.config.working_directory.as_path());
        let backend = BackendClient::connect(
            &self.service.config.backend,
            executable,
            Duration::from_secs(30),
            sandbox,
        )?;
        self.run(backend, opts)
    }

    /// Run the main event loop with an already-connected backend (used directly by tests).
    pub fn run(mut self, mut backend: BackendClient, opts: RunOptions) -> Result<()> {
        let _ctrlc_guard = ctrlc::Guard::install(!opts.once);
        let enabled_virtual = self
            .service
            .config
            .virtual_channels
            .iter()
            .filter(|vc| vc.session.enabled)
            .count();
        eprintln!(
            "Bridge 2.0 已启动 · 后端 {} · {} 个 iLink 账号 · {} 个启用虚拟会话",
            self.service.config.backend,
            self.clients.len(),
            enabled_virtual
        );
        let mut pollers = Vec::new();
        if !opts.virtual_only {
            for (source_id, client) in &self.clients {
                pollers.push(Self::spawn_poller(source_id, client, opts.once));
            }
        }

        // Fire any startup virtual triggers (e.g. `bridge trigger` offline or tests).
        let startup_now = now_unix();
        for (vc_id, reason) in &opts.initial_virtual {
            self.trigger_virtual(&mut backend, vc_id, reason, startup_now)?;
        }

        let mut stop_error: Option<anyhow::Error> = None;
        let mut last_tick = Instant::now();
        let mut last_watch = Instant::now();
        let mut wechat_handled = false;

        loop {
            if self.stop_requested(&opts) {
                eprintln!("收到停止请求，等待当前回合与上传结束...");
                break;
            }

            // 1. Drain iLink batches (cursors were committed before delivery to avoid replay).
            for poller in &mut pollers {
                if poller.failed {
                    continue;
                }
                loop {
                    match poller.events.try_recv() {
                        Ok(Ok(batch)) => {
                            let now = now_unix();
                            let mut produced_action = false;
                            for (msg, token) in batch {
                                match self.receive(&mut backend, msg, &token, now) {
                                    Ok(acted) => {
                                        if acted {
                                            produced_action = true;
                                        }
                                    }
                                    Err(err) => {
                                        self.failed = true;
                                        produced_action = true;
                                        eprintln!(
                                            "处理 iLink 来信失败 · {} · {err:#}",
                                            poller.source_id
                                        );
                                        if stop_error.is_none() {
                                            stop_error = Some(err);
                                        }
                                    }
                                }
                            }
                            if produced_action {
                                poller.handled = true;
                            }
                            if !opts.once || !poller.handled {
                                let _ = poller.ack.send(());
                            }
                        }
                        Ok(Err(err)) => {
                            poller.failed = true;
                            self.failed = true;
                            let note = format!("iLink 账号监听停止 · {} · {err:#}", poller.source_id);
                            eprintln!("{note}");
                            self.record_anomaly(note);
                            if stop_error.is_none() {
                                stop_error = Some(err);
                            }
                            break;
                        }
                        Err(TryRecvError::Empty) => break,
                        Err(TryRecvError::Disconnected) => {
                            poller.failed = true;
                            break;
                        }
                    }
                }
            }

            // 2. Drain personal WeChat messages.
            if self.poll_wechat(&mut backend)? {
                wechat_handled = true;
            }

            // 3. Process file-based control requests from UI / CLI.
            for req in scheduler::drain_controls(&self.service.config.state_dir) {
                let now = now_unix();
                match req {
                    ControlRequest::TriggerVirtual { id, reason } => {
                        let reason = if reason.trim().is_empty() {
                            "手动触发".into()
                        } else {
                            reason
                        };
                        if let Err(err) = self.trigger_virtual(&mut backend, &id, &reason, now) {
                            eprintln!("触发虚拟会话失败 · {id} · {err:#}");
                            let _ = self.scheduler.record_result(
                                &id,
                                now,
                                "error",
                                &err.to_string(),
                                0,
                            );
                        }
                    }
                    ControlRequest::ResetSession { id } => {
                        if let Err(err) = self.reset_session(&mut backend, &id) {
                            eprintln!("重置会话失败 · {id} · {err:#}");
                        }
                    }
                    ControlRequest::ReloadConfig => {
                        if let Err(err) = self.reload_config(&mut pollers, &opts) {
                            eprintln!("配置热更新失败（保留当前配置继续运行）· {err:#}");
                        }
                    }
                }
            }

            // 3b. Automatically detect edits to bridge.yaml / templates.yaml on disk.
            if last_watch.elapsed() >= Duration::from_secs(1) {
                last_watch = Instant::now();
                if self.files_changed()
                    && let Err(err) = self.reload_config(&mut pollers, &opts)
                {
                    // Update stamps so a broken file isn't spammed every second until edited again.
                    self.config_stamp = file_stamp(&self.config_path);
                    self.templates_stamp = self.templates_path.as_deref().and_then(file_stamp);
                    eprintln!("配置热更新失败（保留当前配置继续运行）· {err:#}");
                }
            }

            // 4. Poll backend events (Codex JSON-RPC notifications or OpenCode SSE).
            match backend.read_event(Duration::from_millis(40)) {
                Ok(Some(packet)) => self.handle_backend_packet(&mut backend, &packet)?,
                Ok(None) => {}
                Err(err) => {
                    if self.has_active_work() || !opts.once {
                        return Err(err);
                    }
                }
            }

            // 5. Periodic service ticks, virtual scheduler, and timeout guard.
            if last_tick.elapsed() >= Duration::from_millis(250) {
                last_tick = Instant::now();
                let now = now_unix();
                self.tick_service(&mut backend, now)?;
                if !opts.virtual_only && !opts.once {
                    let anomalies = std::mem::take(&mut self.anomalies);
                    let due = self
                        .scheduler
                        .poll_due(&self.service.config, now, &anomalies);
                    for job in due {
                        if let Err(err) = self.start_virtual(
                            &mut backend,
                            &job.id,
                            &job.prompt,
                            job.trigger_kind,
                            now,
                        ) {
                            eprintln!("定时虚拟会话启动失败 · {} · {err:#}", job.id);
                            let _ = self.scheduler.record_result(
                                &job.id,
                                now,
                                "error",
                                &err.to_string(),
                                0,
                            );
                        }
                    }
                }
                self.check_timeouts(&mut backend)?;
                self.reap_uploads();
            }

            // 6. Exit if all listeners stopped, or when --once work completes.
            if !opts.virtual_only
                && !pollers.is_empty()
                && pollers.iter().all(|p| p.failed)
                && self.wechat.is_none()
                && !self.has_active_work()
            {
                break;
            }
            if opts.once {
                let all_pollers_done = pollers.iter().all(|p| {
                    p.handled
                        || p.failed
                        || (wechat_handled
                            && self
                                .service
                                .config
                                .channel(&p.source_id)
                                .is_some_and(|(_, ch)| !ch.session.enabled))
                });
                if all_pollers_done && !self.has_active_work() {
                    break;
                }
            }
        }

        // Wait for all in-flight uploads before dropping clients and releasing relay.lock.
        for handle in self.uploads.drain(..) {
            if !handle.join().unwrap_or(false) {
                self.failed = true;
            }
        }
        eprintln!("Bridge 2.0 已退出");

        if let Some(err) = stop_error {
            return Err(err);
        }
        if self.failed && opts.once {
            bail!("本次运行存在未完成发送或错误，未自动重试");
        }
        Ok(())
    }

    fn stop_requested(&self, opts: &RunOptions) -> bool {
        if !opts.once && ctrlc::triggered() {
            return true;
        }
        let mut paths = vec![
            self.service.config.state_dir.join("stop.request"),
            PathBuf::from("stop.request"),
        ];
        if let Some(dir) = &opts.stop_dir {
            paths.push(dir.join("stop.request"));
        }
        paths.iter().any(|p| p.exists())
    }

    fn has_active_work(&self) -> bool {
        self.chats.values().any(|c| c.active.is_some()) || !self.virtual_active.is_empty()
    }

    fn record_anomaly(&mut self, msg: String) {
        if self.anomalies.len() < 16 {
            self.anomalies.push(msg);
        }
    }

    fn reap_uploads(&mut self) {
        let mut remaining = Vec::new();
        for handle in self.uploads.drain(..) {
            if handle.is_finished() {
                if !handle.join().unwrap_or(false) {
                    self.failed = true;
                }
            } else {
                remaining.push(handle);
            }
        }
        self.uploads = remaining;
    }

    fn poll_wechat(&mut self, backend: &mut BackendClient) -> Result<bool> {
        let mut incoming = Vec::new();
        let mut disconnected = None;
        if let Some(bridge) = &mut self.wechat {
            loop {
                match bridge.listener.try_recv() {
                    Ok(Some(msg)) => incoming.push(msg),
                    Ok(None) => break,
                    Err(err) => {
                        disconnected = Some(err);
                        break;
                    }
                }
            }
        }
        if let Some(err) = disconnected {
            self.wechat = None;
            let note = format!("个人微信接入停止 · {err:#}");
            eprintln!("{note}");
            self.record_anomaly(note);
        }
        let now = now_unix();
        let mut acted = false;
        for msg in incoming {
            match self.receive(backend, msg, "", now) {
                Ok(did_act) => acted |= did_act,
                Err(err) => {
                    self.failed = true;
                    eprintln!("处理个人微信来信失败 · {err:#}");
                }
            }
        }
        Ok(acted)
    }

    fn refresh_wechat(&mut self, source_id: &str) {
        let Some(bridge) = &mut self.wechat else {
            return;
        };
        let mut bound = self.service.material_sources(source_id);
        if self
            .service
            .config
            .channel(source_id)
            .is_some_and(|(_, ch)| ch.platform == Platform::WeChat)
            && !bound.iter().any(|s| s == source_id)
        {
            bound.push(source_id.to_owned());
        }
        let mut targets: Vec<&mut Message> =
            self.service.sessions.pending_wechat(source_id, &bound);
        targets.extend(bridge.pending.iter_mut());
        if let Err(err) = bridge.listener.refresh(&mut targets) {
            eprintln!("个人微信媒体刷新失败 · {err:#}");
        }
    }

    fn handle_backend_packet(&mut self, backend: &mut BackendClient, packet: &serde_json::Value) -> Result<()> {
        // Check regular chats first.
        let mut matched_chat = None;
        for (id, chat) in &mut self.chats {
            if let Some(active) = &mut chat.active
                && let Some(event) = active.turn.feed(packet)
            {
                matched_chat = Some((id.clone(), event));
                break;
            }
        }
        if let Some((id, event)) = matched_chat {
            return self.on_chat_event(backend, &id, event);
        }

        // Check active virtual channels.
        let mut matched_virtual = None;
        for (id, active) in &mut self.virtual_active {
            if let Some(event) = active.turn.feed(packet) {
                matched_virtual = Some((id.clone(), event));
                break;
            }
        }
        if let Some((id, event)) = matched_virtual {
            return self.on_virtual_event(&id, event);
        }
        Ok(())
    }

    fn tick_service(&mut self, backend: &mut BackendClient, now: u64) -> Result<()> {
        for id in self.service.sessions.due_groups(now) {
            self.refresh_wechat(&id);
        }
        for action in self.service.sessions.tick(now) {
            let id = match &action {
                crate::session::Action::Remind { source_id, .. }
                | crate::session::Action::Idle(source_id) => source_id.clone(),
                crate::session::Action::Start(run, _) | crate::session::Action::Steer(run, _) => {
                    run.source_id.clone()
                }
                crate::session::Action::None | crate::session::Action::Queued => continue,
            };
            let token = self
                .chats
                .get_mut(&id)
                .map(|c| std::mem::take(&mut c.reminder))
                .unwrap_or_default();
            let effects = self.service.action(action)?;
            self.execute(backend, &id, effects, &token)?;
        }
        Ok(())
    }

    fn check_timeouts(&mut self, backend: &mut BackendClient) -> Result<()> {
        let expired_chats: Vec<String> = self
            .chats
            .iter()
            .filter(|(_, c)| c.active.as_ref().is_some_and(|a| a.started.elapsed() > TURN_TIMEOUT))
            .map(|(id, _)| id.clone())
            .collect();
        for id in expired_chats {
            if let Some(active) = &self.chats[&id].active {
                let _ = backend.interrupt(&active.turn);
            }
            self.on_chat_event(backend, &id, AgentEvent::Failed("模型回合超时".into()))?;
        }

        let expired_virtual: Vec<String> = self
            .virtual_active
            .iter()
            .filter(|(_, a)| a.started.elapsed() > TURN_TIMEOUT)
            .map(|(id, _)| id.clone())
            .collect();
        for id in expired_virtual {
            if let Some(active) = self.virtual_active.get(&id) {
                let _ = backend.interrupt(&active.turn);
            }
            self.on_virtual_event(&id, AgentEvent::Failed("虚拟会话回合超时".into()))?;
        }
        Ok(())
    }

    fn receive(
        &mut self,
        backend: &mut BackendClient,
        msg: Message,
        token: &str,
        now: u64,
    ) -> Result<bool> {
        let id = msg.source_id.clone();
        let (contact, ch) = self.service.config.channel(&id).context("来信入口未登记")?;
        let is_group = contact.is_group();
        let platform = ch.platform;
        let uses_session = ch.session.enabled;
        let prefix = ch.effective_prefix(&self.service.config).to_owned();
        let route = ch.route(contact, &self.service.config, &msg.sender.id, true);
        let command = match &msg.items[..] {
            [MessageItem::Text { text }] => text.trim().to_owned(),
            _ => String::new(),
        };

        if platform == Platform::ILink {
            self.contexts.insert(id.clone(), token.into());
            // `/bind` works even when an iLink channel has no active model session.
            if !is_group && command.split_whitespace().next() == Some("/bind") {
                let effects = self.service.ingest(msg, now)?;
                let acted = !effects.is_empty();
                self.dispatch(backend, &id, effects, token, &id)?;
                return Ok(acted);
            }
        }

        // In personal WeChat materials-only mode, a forwarded `/bind ...` is treated as plain material.
        if !is_group && platform == Platform::WeChat && !uses_session && command.starts_with("/bind ")
        {
            if !route.session_id.is_empty() {
                if let Some(chat) = self.chats.get_mut(&route.session_id) {
                    chat.remember(&msg);
                }
                self.service.sessions.stage_material(msg, now, false);
            }
            return Ok(false);
        }

        let owner = route.session_id.clone();
        if owner.is_empty() {
            return Ok(false);
        }
        let private = !is_group && owner == id;
        let context = if !is_group && platform == Platform::WeChat && private {
            self.contexts
                .get(&route.reply_to)
                .cloned()
                .unwrap_or_default()
        } else {
            token.to_owned()
        };
        let token = context.as_str();

        if let Some(chat) = self.chats.get_mut(&owner) {
            if matches!(command.as_str(), "/new" | "/clear") && owner == id {
                chat.waiting.clear();
                chat.reminder.clear();
                if command == "/new" {
                    chat.received.clear();
                }
            }
            if private && msg.attachment_count() > 0 {
                chat.reminder = token.into();
            }
            chat.remember(&msg);
        }

        if (private && msg.has_instruction() && !command.starts_with('/'))
            || (is_group && platform == Platform::WeChat && command.starts_with(&prefix))
        {
            self.refresh_wechat(&id);
        }

        if private {
            let details = msg
                .items
                .iter()
                .filter_map(|item| match item {
                    MessageItem::Unavailable { kind, reason } => {
                        Some(format!("{kind}未能读取（{reason}）"))
                    }
                    _ => None,
                })
                .collect::<Vec<_>>()
                .join("，");
            if !details.is_empty() {
                self.send(&route.reply_to, &details, token);
            }
            if platform == Platform::ILink && !msg.has_instruction() && msg.attachment_count() == 0
            {
                return Ok(!details.is_empty());
            }
        }

        let effects = self.service.ingest(msg, now)?;
        if self.service.take_state_dirty() {
            self.save_sessions()?;
        }
        let acted = !effects.is_empty();
        if effects.iter().any(|e| {
            matches!(
                e,
                Effect::Start { .. } | Effect::Steer { .. } | Effect::Queued
            )
        }) && let Some(chat) = self.chats.get_mut(&owner)
        {
            chat.waiting.push_back(token.into());
        }
        self.execute(backend, &owner, effects, token)?;
        Ok(acted)
    }

    fn on_chat_event(
        &mut self,
        backend: &mut BackendClient,
        id: &str,
        event: AgentEvent,
    ) -> Result<()> {
        let Some(active) = self.chats.get(id).and_then(|c| c.active.as_ref()) else {
            return Ok(());
        };
        let run = active.run_id;
        let session_id = active.turn.session_id().to_owned();
        let token = active.token.clone();
        let target = active.target.clone();
        let elapsed = active.started.elapsed().as_secs_f32();
        let progress = matches!(event, AgentEvent::Progress(_));

        let effects = match event {
            AgentEvent::Delta(_) => return Ok(()),
            AgentEvent::Progress(text) => self.service.progress(id, run, &text)?,
            AgentEvent::Completed(ref text) if text.trim().is_empty() => {
                self.service.empty_reply(id, run)?
            }
            AgentEvent::Completed(text) => {
                let effects = self.service.complete(id, run, &session_id, &text)?;
                self.save_sessions()?;
                effects
            }
            AgentEvent::Failed(reason) => self.service.failed(id, run, &reason)?,
            AgentEvent::Interrupted => self.service.failed(id, run, "回合已中止")?,
        };
        if !progress {
            eprintln!("{} 第 {run} 轮结束 · {elapsed:.1} 秒", backend.name());
            if let Some(chat) = self.chats.get_mut(id) {
                chat.active = None;
            }
        }
        self.dispatch(backend, id, effects, &token, &target)
    }

    fn trigger_virtual(
        &mut self,
        backend: &mut BackendClient,
        vc_id: &str,
        reason: &str,
        now: u64,
    ) -> Result<()> {
        let vc = self
            .service
            .config
            .virtual_channel(vc_id)
            .with_context(|| format!("未配置虚拟会话 · {vc_id}"))?
            .clone();
        ensure!(vc.session.enabled, "虚拟会话 {} 已停用", vc.name);
        let prompt_text = scheduler::build_virtual_prompt(&vc, reason, &self.anomalies, now);
        self.start_virtual(backend, vc_id, &prompt_text, "manual", now)
    }

    fn start_virtual(
        &mut self,
        backend: &mut BackendClient,
        vc_id: &str,
        prompt_text: &str,
        trigger_kind: &str,
        _now: u64,
    ) -> Result<()> {
        if self.virtual_active.contains_key(vc_id) {
            eprintln!("虚拟会话仍在执行中，忽略重复触发 · {vc_id}");
            return Ok(());
        }
        let vc: VirtualChannel = self
            .service
            .config
            .virtual_channel(vc_id)
            .with_context(|| format!("未配置虚拟会话 · {vc_id}"))?
            .clone();
        ensure!(vc.session.enabled, "虚拟会话 {} 已停用", vc.name);

        let (model, effort) = self.service.config.resolve_model(None);
        let model = model.to_owned();
        let effort = effort.to_owned();
        let session_id = if let Some(existing) = self.virtual_threads.get(vc_id) {
            existing.clone()
        } else {
            let native = self.service.state.bindings.get(vc_id).map(String::as_str);
            let base =
                prompt::build_base_instructions(&self.service.config, vc_id, &self.service.templates)?;
            let opened = backend.open_session(
                native,
                &self.service.config.working_directory.to_string_lossy(),
                &vc.name,
                &model,
                &base,
                &self.service.config.codex_project_id,
            )?;
            self.virtual_threads.insert(vc_id.to_owned(), opened.clone());
            eprintln!(
                "{} · {} 已{}虚拟会话",
                vc.name,
                backend.name(),
                if native.is_some() { "恢复" } else { "新建" }
            );
            opened
        };

        let input = AgentRequest {
            prompt: prompt_text.to_owned(),
            images: vec![],
        };
        let turn = backend.start_turn(&session_id, &model, &effort, &input)?;
        eprintln!("{} · 虚拟会话已触发 ({trigger_kind})", vc.name);
        self.virtual_active.insert(
            vc_id.to_owned(),
            ActiveVirtual {
                turn,
                started: Instant::now(),
                trigger_kind: trigger_kind.to_owned(),
            },
        );
        Ok(())
    }

    fn on_virtual_event(&mut self, vc_id: &str, event: AgentEvent) -> Result<()> {
        let now = now_unix();
        match event {
            AgentEvent::Delta(_) | AgentEvent::Progress(_) => return Ok(()),
            AgentEvent::Failed(reason) => {
                self.virtual_active.remove(vc_id);
                eprintln!("虚拟会话失败 · {vc_id} · {reason}");
                let _ = self
                    .scheduler
                    .record_result(vc_id, now, "error", &reason, 0);
                return Ok(());
            }
            AgentEvent::Interrupted => {
                self.virtual_active.remove(vc_id);
                let _ = self
                    .scheduler
                    .record_result(vc_id, now, "error", "回合已中止", 0);
                return Ok(());
            }
            AgentEvent::Completed(text) => {
                let Some(active) = self.virtual_active.remove(vc_id) else {
                    return Ok(());
                };
                let native_id = active.turn.session_id().to_owned();
                let elapsed = active.started.elapsed().as_secs_f32();
                self.service
                    .state
                    .bindings
                    .insert(vc_id.to_owned(), native_id.clone());
                self.save_sessions()?;

                let plan = self.service.virtual_plan(vc_id, &native_id, &text)?;
                let mut sent = 0usize;
                let mut had_error = !plan.errors.is_empty();
                for err in &plan.errors {
                    eprintln!("虚拟会话投递错误 · {vc_id} · {err}");
                }
                for item in plan.deliveries {
                    match item.kind {
                        Kind::Copy | Kind::Reply => {
                            let Some(client) = self.clients.get(&item.target) else {
                                eprintln!("虚拟会话抄送目标不可用 · {}", item.target);
                                had_error = true;
                                continue;
                            };
                            let receipt = client.send(
                                &item.content,
                                None,
                                item.source_session_id.as_deref(),
                            );
                            if accepted(&receipt) {
                                sent += 1;
                            } else {
                                had_error = true;
                            }
                        }
                        Kind::File | Kind::Image => {
                            if !self.clients.contains_key(&item.target) {
                                had_error = true;
                                continue;
                            }
                            match self.allowed_attachment(None, &item.content) {
                                Ok(path) => {
                                    self.send_files(&item.target, "", vec![path]);
                                    sent += 1;
                                }
                                Err(err) => {
                                    eprintln!("虚拟会话附件未发送 · {err}");
                                    had_error = true;
                                }
                            }
                        }
                    }
                }
                let (status, summary) = if had_error {
                    ("error", format!("投递未完全成功 · 已发 {sent} 条"))
                } else if sent == 0 {
                    ("silent", "静默（无需通知）".into())
                } else {
                    ("ok", format!("已抄送 {sent} 条（{}）", active.trigger_kind))
                };
                eprintln!("虚拟会话结束 · {vc_id} · {elapsed:.1} 秒 · {summary}");
                self.scheduler
                    .record_result(vc_id, now, status, &summary, sent)?;
            }
        }
        Ok(())
    }

    fn reset_session(&mut self, backend: &mut BackendClient, id: &str) -> Result<()> {
        if let Some(active) = self.virtual_active.remove(id) {
            let _ = backend.interrupt(&active.turn);
        }
        let archived = self
            .virtual_threads
            .remove(id)
            .or_else(|| {
                self.chats.get_mut(id).and_then(|chat| {
                    if let Some(active) = chat.active.take() {
                        let _ = backend.interrupt(&active.turn);
                    }
                    chat.waiting.clear();
                    chat.reminder.clear();
                    chat.received.clear();
                    chat.thread.take()
                })
            })
            .or_else(|| self.service.state.bindings.remove(id));
        self.service.state.bindings.remove(id);
        let bound = self.service.material_sources(id);
        self.service.sessions.reset(id, &bound);
        if let Some(native) = archived {
            let _ = backend.archive(&native);
        }
        self.save_sessions()?;
        eprintln!("已重置会话绑定 · {id}");
        Ok(())
    }

    fn open_chat(&mut self, backend: &mut BackendClient, id: &str) -> Result<()> {
        let chat = self.chats.get_mut(id).context("未登记会话")?;
        if chat.thread.is_none() {
            let native = self.service.state.bindings.get(id).map(String::as_str);
            let tier = self.service.state.tiers.get(id).map(String::as_str);
            let cfg = &self.service.config;
            let (model, _) = cfg.resolve_model(tier);
            let (contact, _) = cfg.channel(id).context("未找到入口配置")?;
            let base = prompt::build_base_instructions(cfg, id, &self.service.templates)?;
            let cwd = cfg.working_directory.to_string_lossy();
            chat.thread = Some(backend.open_session(
                native,
                &cwd,
                &contact.name,
                model,
                &base,
                &cfg.codex_project_id,
            )?);
            eprintln!(
                "{} · {} 已{}会话",
                contact.name,
                backend.name(),
                if native.is_some() { "恢复" } else { "新建" }
            );
        }
        Ok(())
    }

    fn start_turn(
        &mut self,
        backend: &mut BackendClient,
        id: &str,
        input: &AgentRequest,
    ) -> Result<TurnHandle> {
        self.open_chat(backend, id)?;
        let session_id = self.chats[id].thread.as_deref().unwrap().to_owned();
        let tier = self.service.state.tiers.get(id).map(String::as_str);
        let (model, effort) = self.service.config.resolve_model(tier);
        let (model, effort) = (model.to_owned(), effort.to_owned());
        backend.start_turn(&session_id, &model, &effort, input)
    }

    fn execute(
        &mut self,
        backend: &mut BackendClient,
        id: &str,
        effects: Vec<Effect>,
        token: &str,
    ) -> Result<()> {
        let target = self
            .chats
            .get(id)
            .and_then(|c| c.active.as_ref())
            .map(|a| a.target.clone())
            .unwrap_or_else(|| id.into());
        self.dispatch(backend, id, effects, token, &target)
    }

    fn allowed_attachment(&self, chat_id: Option<&str>, raw: &str) -> Result<PathBuf> {
        let path = Path::new(raw);
        let full = if path.is_absolute() {
            path.to_path_buf()
        } else {
            self.workspace_root.join(path)
        };
        let canonical = full.canonicalize().context("模型指定的附件不存在")?;
        ensure!(canonical.is_file(), "模型指定的附件不是普通文件");
        if let Some(id) = chat_id
            && self
                .chats
                .get(id)
                .is_some_and(|chat| chat.received.contains(&canonical))
        {
            return Ok(canonical);
        }
        ensure!(
            canonical.starts_with(&self.workspace_root)
                && !canonical.starts_with(&self.state_root)
                && canonical != self.config_path,
            "拒绝发送工作目录之外的文件"
        );
        Ok(canonical)
    }

    fn dispatch(
        &mut self,
        backend: &mut BackendClient,
        id: &str,
        effects: Vec<Effect>,
        token: &str,
        target: &str,
    ) -> Result<()> {
        let mut effects = VecDeque::from(effects);
        while let Some(effect) = effects.pop_front() {
            match effect {
                Effect::Start { run, input } => {
                    ensure!(
                        run.source_id == id
                            && self.chats.get(id).is_some_and(|c| c.active.is_none())
                            && self.clients.contains_key(&run.reply_to),
                        "会话状态或回复目标不符 · {id}"
                    );
                    let turn_token = self
                        .chats
                        .get_mut(id)
                        .unwrap()
                        .waiting
                        .pop_front()
                        .unwrap_or_default();
                    let started = Instant::now();
                    let typing_token = if !turn_token.is_empty() {
                        Some(turn_token.as_str())
                    } else {
                        self.contexts.get(&run.reply_to).map(String::as_str)
                    };
                    let typing = self
                        .clients
                        .get(&run.reply_to)
                        .map(|client| client.start_typing(typing_token));
                    let turn = match self.start_turn(backend, id, &input) {
                        Ok(turn) => turn,
                        Err(_) => {
                            drop(typing);
                            self.send(&run.reply_to, "无法启动模型对话，请检查运行日志。", &turn_token);
                            self.failed = true;
                            eprintln!("{} 启动回合失败，请检查 CLI 登录与工作目录", backend.name());
                            self.service.sessions.reset(id, &[]);
                            self.chats.get_mut(id).unwrap().waiting.clear();
                            if self.clients.len() == 1 && self.wechat.is_none() {
                                bail!("{} 启动回合失败", backend.name());
                            }
                            continue;
                        }
                    };
                    eprintln!("{} 第 {} 轮已提交", backend.name(), run.id);
                    self.chats.get_mut(id).unwrap().active = Some(ActiveTurn {
                        run_id: run.id,
                        target: run.reply_to,
                        turn,
                        token: turn_token,
                        started,
                        _typing: typing,
                    });
                }
                Effect::Steer { run, input } => {
                    let chat = self.chats.get_mut(id).context("未登记会话")?;
                    let active = chat
                        .active
                        .as_mut()
                        .filter(|a| a.run_id == run.id)
                        .context("无对应的追加回合")?;
                    let result = backend.steer(&active.turn, &input)?;
                    if result == SteerResult::Accepted {
                        active.token = chat.waiting.pop_front().context("缺少追加上下文")?;
                    }
                    effects.extend(self.service.steered(id, run.id, result)?);
                }
                Effect::Reset { archive, .. } => {
                    self.save_sessions()?;
                    let chat = self.chats.get_mut(id).context("未登记会话")?;
                    if let Some(active) = chat.active.take()
                        && backend.interrupt(&active.turn).is_err()
                    {
                        eprintln!("旧回合中止未确认，已忽略旧回合回复");
                    }
                    if let Some(thread) = chat.thread.take().or(archive)
                        && backend.archive(&thread).is_err()
                    {
                        eprintln!("旧会话归档失败");
                    }
                }
                Effect::Deliver { plan } => {
                    let mut files = vec![];
                    let mut incomplete = !plan.errors.is_empty();
                    for error in &plan.errors {
                        eprintln!("投递未完成 · {error}");
                    }
                    for item in plan.deliveries {
                        match item.kind {
                            Kind::Reply => self.send(&item.target, &item.content, token),
                            Kind::File | Kind::Image => {
                                match self.allowed_attachment(Some(id), &item.content) {
                                    Ok(file) => files.push(file),
                                    Err(err) => {
                                        eprintln!("附件未发送 · {err}");
                                        incomplete = true;
                                    }
                                }
                            }
                            Kind::Copy => {
                                let Some(client) = self.clients.get(&item.target) else {
                                    eprintln!("抄送目标未接入 · {}", item.target);
                                    incomplete = true;
                                    continue;
                                };
                                let receipt = client.send(
                                    &item.content,
                                    None,
                                    item.source_session_id.as_deref(),
                                );
                                if !accepted(&receipt) {
                                    incomplete = true;
                                    let reason = if receipt.error.is_empty() {
                                        "发送未确认"
                                    } else {
                                        &receipt.error
                                    };
                                    if let Ok(parts) =
                                        self.service.copy_failed(&item.recipient, reason)
                                    {
                                        for part in parts {
                                            match part {
                                                OutboundPart::Text(text) => {
                                                    self.send(target, &text, token)
                                                }
                                                OutboundPart::Attachment(path) => {
                                                    self.send_files(target, token, vec![path.into()])
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    if !files.is_empty() {
                        self.send_files(target, token, files);
                    }
                    if incomplete {
                        self.failed = true;
                        self.send(target, "附件或抄送未完成，请检查运行日志。", token);
                    }
                }
                Effect::Notice { target, content } => {
                    self.flush_uploads();
                    self.send(&target, &content, token);
                }
                Effect::Attachment { target, path } => {
                    self.send_files(&target, token, vec![path.into()]);
                    self.flush_uploads();
                }
                Effect::Failed { .. } => {
                    self.failed = true;
                    self.send(target, "本次请求处理失败，请检查运行日志。", token);
                }
                Effect::Unconfirmed { .. } => {
                    let next = self
                        .chats
                        .get_mut(id)
                        .and_then(|c| c.waiting.pop_front())
                        .unwrap_or_else(|| token.to_owned());
                    self.failed = true;
                    self.send(target, "追加结果未确认，未重复提交。", &next);
                }
                Effect::Queued => {}
            }
        }
        Ok(())
    }

    fn flush_uploads(&mut self) {
        for handle in self.uploads.drain(..) {
            if !handle.join().unwrap_or(false) {
                self.failed = true;
            }
        }
    }

    fn send_files(&mut self, target: &str, token: &str, files: Vec<PathBuf>) {
        let Some(client) = self.clients.get(target).cloned() else {
            self.failed = true;
            eprintln!("附件发送目标未接入 · {target}");
            return;
        };
        let token = (!token.is_empty()).then(|| token.to_owned());
        self.uploads.push(thread::spawn(move || {
            let mut sent = ImageDedup::default();
            for path in files {
                match client.send_file_once(&path, token.as_deref(), &mut sent) {
                    Ok(None) => continue,
                    Ok(Some(receipt)) if accepted(&receipt) => {}
                    result => {
                        if let Err(err) = result {
                            eprintln!("附件上传失败 · {err}");
                        }
                        let _ = client.send("附件未完整发送，请检查运行日志。", token.as_deref(), None);
                        return false;
                    }
                }
            }
            true
        }));
    }

    fn save_sessions(&self) -> Result<()> {
        let path = self.service.config.state_dir.join("sessions.json");
        let temp = path.with_extension("tmp");
        let state = json!({
            "account": self.service.config.state_account(),
            "backend": self.service.config.backend,
            "sessions": self.service.state.all_bindings(),
            "tiers": self.service.state.tiers,
        });
        fs::write(&temp, serde_json::to_vec(&state)?)?;
        fs::rename(temp, path)?;
        Ok(())
    }

    fn send(&mut self, target: &str, text: &str, token: &str) {
        if text.trim().is_empty() {
            return;
        }
        let Some(client) = self.clients.get(target) else {
            self.failed = true;
            eprintln!("发送目标未接入 · {target}");
            return;
        };
        let sent = Instant::now();
        let ctx = (!token.is_empty()).then_some(token);
        let receipt = client.send(text, ctx, None);
        if accepted(&receipt) {
            let label = self
                .service
                .config
                .channel(target)
                .map(|(c, _)| c.name.as_str())
                .unwrap_or(target);
            eprintln!(
                "{label} · iLink 已受理文字 · {} 毫秒",
                sent.elapsed().as_millis()
            );
        } else {
            self.failed = true;
        }
    }
}

fn accepted(reply: &Receipt) -> bool {
    if reply.status == Status::Sent {
        return true;
    }
    eprintln!(
        "iLink 发送 {:?} HTTP {} ret={:?} errcode={:?} {}",
        reply.status, reply.http, reply.ret, reply.errcode, reply.error
    );
    false
}
