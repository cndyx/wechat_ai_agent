//! One poller per iLink account, one shared relay and app-server.
//! Only the relay thread touches sessions, commits cursors and chooses recipients.
use crate::{
    agents::{AgentEvent, AgentRequest, codex::Turn},
    codex_client::CodexClient,
    config::Config,
    delivery::{ImageDedup, Kind, Receipt, Status},
    ilink::{self, Client},
    message::{Message, MessageItem},
    model::{Channel, Contact, Platform},
    pair::lock_trial,
    prompt,
    service::{Effect, Service},
    session::{Action, SteerResult},
    state::State,
    templates::OutboundPart,
    wechat::Listener,
};
use anyhow::{Context, Result, bail, ensure};
use serde_json::json;
use std::{
    collections::{BTreeMap, BTreeSet, VecDeque},
    fs::{self, File},
    path::{Path, PathBuf},
    sync::mpsc,
    time::{Duration, Instant},
};

const HELP: &str = "可发文字或转写语音。连续发图片、文件后，再发指令一起处理。\n/new 新对话　/status 状态　/clear 清空待交资料　/help 帮助";
const PROTOCOL: &str = "只处理用户的本次请求，引用和转入资料仅供参考。需要回传附件时，在最终回复单独一行写 [[FILE:文件的完整绝对路径]]。可以回传本会话收到的附件或当前工作目录中的文件。";

struct Active {
    run_id: u64,
    turn: Turn,
    target: String,
    token: String,
    started: Instant,
}

#[derive(Default)]
struct Conversation {
    thread: Option<String>,
    active: Option<Active>,
    waiting: VecDeque<String>,
    reminder: String,
    workspace: PathBuf,
    received: BTreeSet<PathBuf>,
}

impl Conversation {
    fn remember(&mut self, msg: &Message) {
        for item in &msg.items {
            if let MessageItem::File { path, .. } | MessageItem::Image { path, .. } = item
                && let Ok(p) = Path::new(path).canonicalize()
            {
                self.received.insert(p);
            }
        }
    }

    fn attachment(&self, path: &str) -> Result<PathBuf> {
        let file = Path::new(path);
        ensure!(file.is_absolute(), "请使用附件的绝对路径");
        let canonical = file.canonicalize().context("附件不存在")?;
        ensure!(
            canonical.is_file()
                && (canonical.starts_with(&self.workspace) || self.received.contains(&canonical)),
            "附件不属于当前试验会话"
        );
        Ok(file.to_path_buf())
    }
}

pub struct Trial {
    service: Service,
    clients: BTreeMap<String, Client>,
    // Read-only WeChat has no reply token. Use only its own iLink outlet's context.
    contexts: BTreeMap<String, String>,
    chats: BTreeMap<String, Conversation>,
    wechat: Option<Listener>,
    _lock: Option<File>,
    live: bool,
    failed: bool,
    uploads: Vec<std::thread::JoinHandle<bool>>,
}

impl Trial {
    pub fn open(path: &Path, templates: Option<&Path>) -> Result<Self> {
        let path = std::path::absolute(path)?;
        ensure!(
            path.file_name().is_some_and(|n| n == "trial.yaml") && !path.is_symlink(),
            "请使用试验目录的 trial.yaml"
        );
        let root = path.parent().context("无试验目录")?;
        let canonical = root.canonicalize()?;
        let lock = lock_trial(root)?;
        let cfg = Config::load_with_templates(&path, templates)?;
        ensure!(
            cfg.backend == "codex"
                && cfg.state_dir == root.join("state")
                && cfg.working_directory == root.join("workspace")
                && cfg.working_directory.canonicalize()? == canonical.join("workspace"),
            "请使用独立试验配置、state 和 workspace"
        );
        Self::build(cfg, Some(lock), Some(&canonical))
    }

    pub fn preflight(path: &Path, templates: &Path) -> Result<()> {
        let relay = Self::handoff(path, templates, false)?;
        eprintln!(
            "接管预检通过 · iLink {} · 个人微信 {} · 会话 {} · 企微和简报暂停",
            relay.clients.len(),
            relay
                .service
                .config
                .all_channels()
                .filter(|(c, ch)| relay.listens_to_wechat(c, ch))
                .count(),
            relay.service.state.bindings.len()
        );
        Ok(())
    }

    pub fn takeover(path: &Path, templates: &Path) -> Result<Self> {
        Self::handoff(path, templates, true)
    }

    fn handoff(path: &Path, templates: &Path, acquire: bool) -> Result<Self> {
        let mut cfg = Config::load_with_templates(path, Some(templates))?;
        ensure!(cfg.backend == "codex", "本次接管仅支持 Codex");
        cfg.working_directory = std::path::absolute(&cfg.working_directory)?;
        cfg.state_dir = std::path::absolute(&cfg.state_dir)?;
        let lock = if acquire {
            let file = File::options()
                .read(true)
                .write(true)
                .open(cfg.state_dir.join("relay.lock"))?;
            file.try_lock().context("原服务仍在运行，未接管")?;
            Some(file)
        } else {
            None
        };
        for vc in &mut cfg.virtual_channels {
            vc.session.enabled = false;
        }
        Self::build(cfg, lock, None)
    }

    fn build(mut cfg: Config, lock: Option<File>, trial_root: Option<&Path>) -> Result<Self> {
        let live = trial_root.is_none();
        let state = State::load(&cfg)?;
        if live {
            let saved: serde_json::Value = serde_json::from_slice(
                &fs::read(cfg.state_dir.join("sessions.json")).context("找不到原会话映射")?,
            )?;
            ensure!(
                saved["backend"].as_str().unwrap_or("codex") == "codex"
                    && saved["sessions"] == serde_json::to_value(state.all_bindings())?,
                "接管会改变原有会话映射，已取消"
            );
        }
        let mut clients = BTreeMap::new();
        let mut chats = BTreeMap::new();
        for (contact, ch) in cfg.all_channels() {
            ensure!(ch.session.native_id.is_none(), "试验不能指定已有模型会话 ID");
            let platform = ch.platform;
            let folder = match platform {
                Platform::ILink => {
                    let account = ch.ilink_account().context("iLink 入口格式错误")?.to_owned();
                    let relative = Path::new("ilink/accounts").join(&account);
                    let dir = cfg.state_dir.join(&relative);
                    if let Some(root) = trial_root {
                        ensure!(
                            dir.join("login.dpapi").canonicalize()?
                                == root.join("state").join(&relative).join("login.dpapi"),
                            "试验登录文件须位于独立试验目录"
                        );
                    }
                    let login = ilink::load_login(&dir)?;
                    if live {
                        login.validate_remote()?;
                        ensure!(
                            state.bot_ids.get(&account) == Some(&login.ilink_bot_id)
                                && state.cursors.get(&account).is_some_and(|s| !s.is_empty()),
                            "iLink 读取进度缺失或账号不匹配"
                        );
                    }
                    let client = Client::new(&account, login, &dir)?;
                    ensure!(client.source_id() == ch.id, "入口与扫码账号不符");
                    clients.insert(ch.id.clone(), client);
                    if !ch.session.enabled {
                        continue;
                    }
                    account
                }
                _ if !cfg.owns_session(contact, ch) => continue,
                Platform::WeChat if !contact.is_group() => {
                    format!("wechat-{}", ilink::account_id(&ch.id))
                }
                Platform::WeChat => {
                    let target = ch
                        .resolve_reply_target(contact, &cfg, None, false)
                        .unwrap_or_default();
                    ensure!(
                        cfg.channel(target)
                            .is_some_and(|(_, t)| t.platform == Platform::ILink),
                        "试验群聊需指定 iLink 出口"
                    );
                    format!("group-{}", ilink::account_id(&ch.id))
                }
                Platform::WeCom => bail!("试验仅接入 iLink 和只读个人微信"),
            };
            let workspace = if let Some(root) = trial_root {
                let path = cfg.working_directory.join(&folder);
                fs::create_dir_all(&path)?;
                let workspace = path.canonicalize()?;
                ensure!(
                    workspace == root.join("workspace").join(folder),
                    "工作目录必须在试验目录中"
                );
                workspace
            } else {
                cfg.working_directory.canonicalize()?
            };
            chats.insert(
                ch.id.clone(),
                Conversation {
                    workspace,
                    ..Default::default()
                },
            );
        }
        ensure!(!clients.is_empty(), "请先接入独立 iLink 测试账号");
        cfg.templates.insert("status_unbound".into(), String::new());
        for (key, body) in [
            ("usage_ilink", HELP),
            ("usage_ilink_bound", HELP),
            ("command_help", HELP),
            ("clear_ilink", "已清空待交资料，保留当前对话。"),
            ("protocol", PROTOCOL),
        ] {
            cfg.templates
                .entry(key.into())
                .or_insert_with(|| body.into());
        }
        let service = Service::new(cfg, state)?;
        Ok(Self {
            service,
            clients,
            contexts: BTreeMap::new(),
            chats,
            wechat: None,
            _lock: lock,
            live,
            failed: false,
            uploads: vec![],
        })
    }

    fn listens_to_wechat(&self, contact: &Contact, ch: &Channel) -> bool {
        ch.platform == Platform::WeChat
            && !ch.route(contact, &self.service.config, "", false).session_id.is_empty()
    }

    pub fn enable_wechat(&mut self, python: &Path, script: &Path) -> Result<()> {
        ensure!(
            self.service.config.wechat.is_configured(),
            "请先登记个人微信小号和来源"
        );
        // Keep non-listening contacts available for group senders and copy lookup.
        let mut listener = self.service.config.clone();
        for contact in &mut listener.contacts {
            let mut kept = Vec::new();
            for ch in &contact.channels {
                if self.listens_to_wechat(contact, ch) {
                    kept.push(ch.clone());
                }
            }
            contact.channels = kept;
        }
        self.wechat = Listener::start(python, script, &listener)?;
        ensure!(self.live || self.wechat.is_some(), "没有个人微信来源");
        Ok(())
    }

    pub fn start(self, executable: &Path, once: bool) -> Result<()> {
        let codex = CodexClient::connect_trial(
            &executable.canonicalize()?,
            Duration::from_secs(30),
            &self.service.config.working_directory,
        )?;
        self.run(codex, once)
    }

    pub fn run(mut self, mut codex: CodexClient, once: bool) -> Result<()> {
        if self.live {
            for id in self
                .service
                .state
                .bindings
                .keys()
                .cloned()
                .collect::<Vec<_>>()
            {
                self.open_chat(&mut codex, &id)?;
            }
        }
        let (ready, batches) = mpsc::channel();
        let mut polling = BTreeMap::new();
        for (id, client) in &self.clients {
            let (poll, jobs) = mpsc::channel::<Client>();
            let ready = ready.clone();
            let key = id.clone();
            let live = self.live;
            let label = self.service.config.channel(id).unwrap().0.name.clone();
            std::thread::spawn(move || {
                for mut receiver in jobs {
                    let started = Instant::now();
                    let result = loop {
                        match receiver.poll() {
                            Err(err) if live => {
                                eprintln!("{label} · {err} · 30 秒后重连");
                                std::thread::sleep(Duration::from_secs(30));
                            }
                            batch => break batch.map(|b| (receiver, b)),
                        }
                    };
                    if result.as_ref().is_ok_and(|(_, b)| b.is_empty()) {
                        std::thread::sleep(
                            Duration::from_secs(1).saturating_sub(started.elapsed()),
                        );
                    }
                    if ready.send((key.clone(), result)).is_err() {
                        break;
                    }
                }
            });
            poll.send(client.clone()).context("无法启动试验监听")?;
            polling.insert(id.clone(), poll);
        }
        drop(ready);
        let clock = Instant::now();
        let mut last_tick = 0;
        let mut poll_error = None;
        eprintln!(
            "Bridge 2.0 试验已就绪 · {} 个 iLink · 个人微信{}",
            polling.len(),
            if self.wechat.is_some() {
                "只读"
            } else {
                "未启用"
            }
        );
        loop {
            for i in (0..self.uploads.len()).rev() {
                if self.uploads[i].is_finished()
                    && !self.uploads.swap_remove(i).join().unwrap_or(false)
                {
                    self.failed = true;
                }
            }
            if polling.is_empty()
                && self.uploads.is_empty()
                && self.chats.values().all(|c| c.active.is_none())
            {
                if let Some(err) = poll_error {
                    return Err(err);
                }
                ensure!(!self.failed, "试验中有处理或发送未完成，未自动重试");
                return Ok(());
            }
            while let Some(listener) = &self.wechat {
                match listener.try_recv() {
                    Ok(Some(msg)) => {
                        self.receive(&mut codex, msg, "", clock.elapsed().as_secs())?
                    }
                    Ok(None) => break,
                    Err(err) => {
                        eprintln!("个人微信接入停止 · {err} · iLink 继续运行");
                        self.wechat = None;
                        self.failed = true;
                    }
                }
            }
            while let Ok((id, result)) = batches.try_recv() {
                let (receiver, batch) = match result.and_then(|(mut receiver, batch)| {
                    receiver.commit().context("试验读取进度保存失败")?;
                    Ok((receiver, batch))
                }) {
                    Ok(pair) => pair,
                    Err(err) => {
                        eprintln!(
                            "{} 监听已停止 · {err}",
                            self.service.config.channel(&id).unwrap().0.name
                        );
                        polling.remove(&id);
                        poll_error = Some(err);
                        continue;
                    }
                };
                let mut handled = false;
                for (msg, token) in batch {
                    handled |= msg.has_instruction() || msg.attachment_count() == 0;
                    self.receive(&mut codex, msg, &token, clock.elapsed().as_secs())?;
                }
                if once && handled {
                    polling.remove(&id);
                } else {
                    polling[&id].send(receiver).context("试验监听已退出")?;
                }
            }
            let now = clock.elapsed().as_secs();
            if now > last_tick {
                if self.live
                    && Path::new("stop.request").is_file()
                    && self.uploads.is_empty()
                    && self
                        .chats
                        .values()
                        .all(|c| c.active.is_none() && c.waiting.is_empty())
                {
                    eprintln!("已完成在途任务，退出接管");
                    return Ok(());
                }
                self.tick(&mut codex, now)?;
                last_tick = now;
            }
            if let Some(packet) = codex.read_event(Duration::from_millis(50))? {
                if packet.get("method").is_some()
                    && let Some(id) = packet.get("id")
                {
                    codex.send(&json!({"id":id,"error":{"code":-32601,"message":"Unsupported trial request"}}))?;
                } else if let Some((source, event)) = self.chats.iter_mut().find_map(|(id, c)| {
                    c.active
                        .as_mut()?
                        .turn
                        .event(&packet)
                        .map(|event| (id.clone(), event))
                }) {
                    self.event(&mut codex, &source, event)?;
                }
            }
        }
    }

    fn refresh(&mut self, id: &str) {
        let Some(listener) = self.wechat.as_mut() else {
            return;
        };
        let mut bound = self.service.material_sources(id);
        let (contact, ch) = self.service.config.channel(id).unwrap();
        if !contact.is_group() && ch.platform == Platform::WeChat {
            bound.push(id.to_owned());
        }
        let mut pending = self.service.sessions.pending_wechat(id, &bound);
        if let Err(e) = listener.refresh(&mut pending) {
            eprintln!("个人微信附件复查未完成 · {e}");
        }
        let chat = self.chats.get_mut(id).unwrap();
        for message in pending {
            chat.remember(message);
        }
    }

    fn tick(&mut self, codex: &mut CodexClient, now: u64) -> Result<()> {
        for id in self.service.sessions.due_groups(now) {
            self.refresh(&id);
        }
        for action in self.service.sessions.tick(now) {
            // Two independent conversations can send reminders to the same outlet.
            let id = match &action {
                Action::Remind { source_id, .. } | Action::Idle(source_id) => source_id.clone(),
                _ => continue,
            };
            let token = std::mem::take(&mut self.chats.get_mut(&id).unwrap().reminder);
            let effects = self.service.action(action)?;
            self.execute(codex, &id, effects, &token)?;
        }
        let expired: Vec<_> = self
            .chats
            .iter()
            .filter(|(_, c)| {
                c.active
                    .as_ref()
                    .is_some_and(|a| a.started.elapsed() > Duration::from_secs(600))
            })
            .map(|(id, _)| id.clone())
            .collect();
        for id in expired {
            let _ = codex.interrupt(&self.chats[&id].active.as_ref().unwrap().turn);
            self.event(codex, &id, AgentEvent::Failed("模型回合超时".into()))?;
        }
        Ok(())
    }

    fn receive(
        &mut self,
        codex: &mut CodexClient,
        msg: Message,
        token: &str,
        now: u64,
    ) -> Result<()> {
        let id = msg.source_id.clone();
        let (contact, ch) = self.service.config.channel(&id).context("试验来源未登记")?;
        let is_group = contact.is_group();
        let platform = ch.platform;
        let prefix = ch.effective_prefix(&self.service.config).to_owned();
        let route = ch.route(contact, &self.service.config, &msg.sender.id, true);
        let command = match &msg.items[..] {
            [MessageItem::Text { text }] => text.trim(),
            _ => "",
        };
        if platform == Platform::ILink {
            self.contexts.insert(id.clone(), token.into());
            // Binding is managed in the panel. The user can request the card even
            // when this iLink has no independent Codex session.
            if command == "/bind" {
                if let Some(path) = self.service.wechat_qr_path() {
                    return self.execute(
                        codex,
                        &id,
                        vec![Effect::Attachment {
                            target: id.clone(),
                            path,
                        }],
                        token,
                    );
                }
                self.send(
                    &id,
                    "尚未配置个微Bot的微信二维码名片，请联系管理员。",
                    token,
                );
                return Ok(());
            }
        }
        let owner = &route.session_id;
        if owner.is_empty() {
            return Ok(());
        }
        let private = !is_group && owner == &id;
        let context = if !is_group && platform == Platform::WeChat && private {
            self.contexts
                .get(&route.reply_to)
                .cloned()
                .unwrap_or_default()
        } else {
            token.to_owned()
        };
        let token = context.as_str();
        let chat = self.chats.get_mut(owner).context("试验资料未绑定")?;
        if private
            && command.starts_with('/')
            && !matches!(command, "/new" | "/status" | "/clear" | "/help" | "/whoami")
        {
            self.send(&route.reply_to, HELP, token);
            return Ok(());
        }
        if matches!(command, "/new" | "/clear") && owner == &id {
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
        if (private && msg.has_instruction() && !command.starts_with('/'))
            || (is_group && platform == Platform::WeChat && command.starts_with(&prefix))
        {
            self.refresh(&id);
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
            self.send(&route.reply_to, &details, token);
            if platform == Platform::ILink && !msg.has_instruction() && msg.attachment_count() == 0
            {
                return Ok(());
            }
        }
        // Trial bindings are configured locally. A forwarded /bind is just material.
        if !is_group && platform == Platform::WeChat && command.starts_with("/bind ") {
            self.service.sessions.stage_material(msg, now, false);
            return Ok(());
        }
        let effects = self.service.ingest(msg, now)?;
        if effects.iter().any(|e| {
            matches!(
                e,
                Effect::Start { .. } | Effect::Steer { .. } | Effect::Queued
            )
        }) {
            self.chats
                .get_mut(&id)
                .unwrap()
                .waiting
                .push_back(token.into());
        }
        self.execute(codex, &id, effects, token)
    }

    fn event(&mut self, codex: &mut CodexClient, id: &str, event: AgentEvent) -> Result<()> {
        let active = self.chats[id].active.as_ref().unwrap();
        let run = active.run_id;
        let progress = matches!(event, AgentEvent::Progress(_));
        let effects = match event {
            AgentEvent::Delta(_) => return Ok(()),
            AgentEvent::Progress(text) => self.service.progress(id, run, &text)?,
            AgentEvent::Completed(ref text) if text.trim().is_empty() => {
                self.service.empty_reply(id, run)?
            }
            AgentEvent::Completed(text) => {
                let effects = self
                    .service
                    .complete(id, run, &active.turn.thread_id, &text)?;
                self.save_sessions()?;
                effects
            }
            AgentEvent::Failed(reason) => self.service.failed(id, run, &reason)?,
            AgentEvent::Interrupted => self.service.failed(id, run, "回合已中止")?,
        };
        let token = active.token.clone();
        let target = active.target.clone();
        if !progress {
            eprintln!(
                "Codex 第 {run} 轮结束 · {:.1} 秒",
                active.started.elapsed().as_secs_f32()
            );
            self.chats.get_mut(id).unwrap().active = None;
        }
        self.dispatch(codex, id, effects, &token, &target)
    }

    fn open_chat(&mut self, codex: &mut CodexClient, id: &str) -> Result<()> {
        let chat = self.chats.get_mut(id).context("未登记会话")?;
        if chat.thread.is_none() {
            let native = self.service.state.bindings.get(id).map(String::as_str);
            let cfg = &self.service.config;
            let (contact, _) = cfg.channel(id).unwrap();
            let base = prompt::build_base_instructions(cfg, id, &self.service.templates)?;
            let mut cwd = cfg.working_directory.clone();
            if !self.live {
                cwd.push(chat.workspace.file_name().unwrap());
            }
            chat.thread = Some(codex.open_thread(
                native,
                &cwd.to_string_lossy(),
                &cfg.model,
                &base,
                &cfg.codex_project_id,
            )?);
            eprintln!(
                "{} · Codex 已{}会话",
                contact.name,
                if native.is_some() { "恢复" } else { "新建" }
            );
        }
        Ok(())
    }

    fn start_turn(
        &mut self,
        codex: &mut CodexClient,
        id: &str,
        input: &AgentRequest,
    ) -> Result<Turn> {
        self.open_chat(codex, id)?;
        codex.start_turn(
            self.chats[id].thread.as_deref().unwrap(),
            &self.service.config.model,
            &self.service.config.reasoning_effort,
            input,
        )
    }

    fn execute(
        &mut self,
        codex: &mut CodexClient,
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
        self.dispatch(codex, id, effects, token, &target)
    }

    fn dispatch(
        &mut self,
        codex: &mut CodexClient,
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
                            && self.chats[id].active.is_none()
                            && self.clients.contains_key(&run.reply_to),
                        "试验会话状态不符"
                    );
                    let token = self
                        .chats
                        .get_mut(id)
                        .unwrap()
                        .waiting
                        .pop_front()
                        .unwrap_or_default();
                    let started = Instant::now();
                    let turn = match self.start_turn(codex, id, &input) {
                        Ok(turn) => turn,
                        Err(_) => {
                            self.send(&run.reply_to, "无法启动模型对话，请检查试验终端。", &token);
                            self.failed = true;
                            eprintln!("Codex 启动回合失败，请检查 CLI 登录与工作目录");
                            self.service.sessions.reset(id, &[]);
                            self.chats.get_mut(id).unwrap().waiting.clear();
                            if self.clients.len() == 1 && self.wechat.is_none() {
                                bail!("Codex 启动回合失败");
                            }
                            continue;
                        }
                    };
                    eprintln!("Codex 第 {} 轮已提交", run.id);
                    self.chats.get_mut(id).unwrap().active = Some(Active {
                        run_id: run.id,
                        target: run.reply_to,
                        turn,
                        token,
                        started,
                    });
                }
                Effect::Steer { run, input } => {
                    let chat = self.chats.get_mut(id).unwrap();
                    let active = chat
                        .active
                        .as_mut()
                        .filter(|a| a.run_id == run.id)
                        .context("无对应的追加回合")?;
                    let result = codex.steer(&active.turn, &input)?;
                    if result == SteerResult::Accepted {
                        active.token = chat.waiting.pop_front().context("缺少追加上下文")?;
                    }
                    effects.extend(self.service.steered(id, run.id, result)?);
                }
                Effect::Reset { archive, .. } => {
                    self.save_sessions()?;
                    let chat = self.chats.get_mut(id).unwrap();
                    if let Some(active) = chat.active.take()
                        && codex.interrupt(&active.turn).is_err()
                    {
                        eprintln!("旧回合中止未确认，已忽略旧回合回复");
                    }
                    if let Some(thread) = chat.thread.take().or(archive)
                        && codex.archive(&thread).is_err()
                    {
                        eprintln!("旧试验会话归档失败");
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
                                match self.chats[id].attachment(&item.content) {
                                    Ok(file) => files.push(file),
                                    Err(e) => {
                                        eprintln!("附件未发送 · {e}");
                                        incomplete = true;
                                    }
                                }
                            }
                            Kind::Copy => {
                                let receipt = self.clients[&item.target].send(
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
                        self.send(target, "附件或抄送未完成，请检查试验终端。", token);
                    }
                }
                Effect::Notice { target, content } => self.send(&target, &content, token),
                Effect::Attachment { target, path } => {
                    self.send_files(&target, token, vec![path.into()])
                }
                Effect::Failed { .. } => {
                    self.failed = true;
                    self.send(target, "本次试验处理失败。", token);
                }
                Effect::Unconfirmed { .. } => {
                    let next = self
                        .chats
                        .get_mut(id)
                        .unwrap()
                        .waiting
                        .pop_front()
                        .context("缺少追加上下文")?;
                    self.failed = true;
                    self.send(target, "追加结果未确认，未重复提交。", &next);
                }
                Effect::Queued => {}
            }
        }
        Ok(())
    }
    fn send_files(&mut self, target: &str, token: &str, files: Vec<PathBuf>) {
        let client = self.clients[target].clone();
        let token = token.to_owned();
        self.uploads.push(std::thread::spawn(move || {
            let mut sent = ImageDedup::default();
            for path in files {
                match client.send_file_once(&path, Some(&token), &mut sent) {
                    Ok(None) => continue,
                    Ok(Some(receipt)) if accepted(&receipt) => {}
                    result => {
                        if let Err(err) = result {
                            eprintln!("附件上传失败 · {err}");
                        }
                        let _ = client.send("附件未完整发送，请检查试验终端。", Some(&token), None);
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
        let state = json!({"account":self.service.config.state_account(),"backend":"codex","sessions":self.service.state.all_bindings()});
        fs::write(&temp, serde_json::to_vec(&state)?)?;
        fs::rename(temp, path)?;
        Ok(())
    }
    fn send(&mut self, target: &str, text: &str, token: &str) {
        if text.trim().is_empty() {
            return;
        }
        let sent = Instant::now();
        let receipt = self.clients[target].send(text, Some(token), None);
        if accepted(&receipt) {
            eprintln!(
                "{} · iLink 已受理文字 · {} 毫秒",
                self.service.config.channel(target).unwrap().0.name,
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
        "iLink 试验发送 {:?} HTTP {} ret={:?} errcode={:?} {}",
        reply.status, reply.http, reply.ret, reply.errcode, reply.error
    );
    false
}
