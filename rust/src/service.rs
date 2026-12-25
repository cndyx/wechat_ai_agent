//! Deterministic relay. Network transports execute the effects, the preview
//! command only prints them. All conversation mutations go through Sessions.
use crate::{
    agents::AgentRequest,
    config::Config,
    delivery::{self, Delivery, Kind, Plan},
    message::{Message, MessageItem},
    model::{Channel, Contact, ModelTiers, Platform, SessionKind},
    prompt,
    session::{Action, Batch, Run, Sessions, SteerResult},
    state::State,
    templates::{FieldValue, OutboundPart, Templates},
};
use anyhow::{Context, Result, bail, ensure};
use serde::Serialize;
use serde_json::json;
use std::collections::BTreeMap;

#[derive(Debug, Serialize)]
#[serde(tag = "effect", rename_all = "snake_case")]
pub enum Effect {
    Start {
        run: Run,
        input: AgentRequest,
    },
    Steer {
        run: Run,
        input: AgentRequest,
    },
    Queued,
    Notice {
        target: String,
        content: String,
    },
    Attachment {
        target: String,
        path: String,
    },
    Deliver {
        plan: Plan,
    },
    Reset {
        source_id: String,
        interrupt: Option<u64>,
        archive: Option<String>,
    },
    Unconfirmed {
        run_id: u64,
    },
    Failed {
        run_id: u64,
        reason: String,
    },
}

/// Read-only controlled template variable reader over domain objects.
/// Keeps `templates::engine` free of domain dependencies while eliminating
/// repetitive per-call key-value slices across `Service`.
#[derive(Clone, Copy)]
struct Scope<'a> {
    config: &'a Config,
    state: &'a State,
    contact: Option<&'a Contact>,
    channel: Option<&'a Channel>,
    contact_name_override: Option<&'a str>,
    contact_icon_override: Option<&'a str>,
    content: Option<&'a str>,
    recipient: Option<&'a str>,
    reason: Option<&'a str>,
    run_id: Option<u64>,
    attachments: Option<usize>,
    session_id_override: Option<&'a str>,
    bound_hint: Option<bool>,
}

impl<'a> Scope<'a> {
    fn new(config: &'a Config, state: &'a State) -> Self {
        Self {
            config,
            state,
            contact: None,
            channel: None,
            contact_name_override: None,
            contact_icon_override: None,
            content: None,
            recipient: None,
            reason: None,
            run_id: None,
            attachments: None,
            session_id_override: None,
            bound_hint: None,
        }
    }

    fn with_channel(mut self, contact: &'a Contact, channel: &'a Channel) -> Self {
        self.contact = Some(contact);
        self.channel = Some(channel);
        self
    }

    fn with_contact_name(mut self, name: &'a str) -> Self {
        self.contact_name_override = Some(name);
        self
    }

    fn with_contact_icon(mut self, icon: &'a str) -> Self {
        self.contact_icon_override = Some(icon);
        self
    }

    fn with_content(mut self, content: &'a str) -> Self {
        self.content = Some(content);
        self
    }

    fn with_recipient(mut self, recipient: &'a str) -> Self {
        self.recipient = Some(recipient);
        self
    }

    fn with_reason(mut self, reason: &'a str) -> Self {
        self.reason = Some(reason);
        self
    }

    fn with_run(mut self, run_id: u64) -> Self {
        self.run_id = Some(run_id);
        self
    }

    fn with_attachments(mut self, count: usize) -> Self {
        self.attachments = Some(count);
        self
    }

    fn with_session_id(mut self, id: &'a str) -> Self {
        self.session_id_override = Some(id);
        self
    }

    fn with_bound(mut self, bound: bool) -> Self {
        self.bound_hint = Some(bound);
        self
    }

    fn wechat_bot_name(&self) -> &str {
        if let Some(name) = self.config.wechat.display_name() {
            return name;
        }
        let bound = self.bound_hint.unwrap_or_else(|| {
            self.channel
                .is_some_and(|ch| self.config.bound_channels_for(&ch.id).next().is_some())
        });
        if bound {
            "已绑定的个人微信私聊"
        } else {
            "已接入的个人微信私聊"
        }
    }

    fn resolve(&self, var: &str) -> Result<FieldValue> {
        match var.split_once('.') {
            None => match var {
                "content" => Ok(self.content.context("缺少 <content>")?.into()),
                "recipient" => Ok(self.recipient.context("缺少 <recipient>")?.into()),
                "reason" => Ok(self.reason.context("缺少 <reason>")?.into()),
                _ => bail!("未知模板变量 <{var}>"),
            },
            Some(("contact", "name")) => {
                let name = self
                    .contact_name_override
                    .or_else(|| self.contact.map(|c| c.name.as_str()))
                    .context("缺少 <contact.name>")?;
                Ok(name.into())
            }
            Some(("contact", "icon")) => {
                let icon = self
                    .contact_icon_override
                    .or_else(|| self.contact.map(Contact::icon))
                    .unwrap_or("👤");
                Ok(icon.into())
            }
            Some(("channel", field)) => {
                let ch = self.channel.context("缺少渠道上下文")?;
                match field {
                    "id" => Ok(ch.id.as_str().into()),
                    "type" => Ok(ch.platform.name().into()),
                    "role" => {
                        let kind = if self.contact.is_some_and(Contact::is_group) {
                            SessionKind::Group
                        } else {
                            SessionKind::Private
                        };
                        Ok(ch.session.role_summary(kind).into())
                    }
                    "bindings" => {
                        let names = self
                            .config
                            .bound_channels_for(&ch.id)
                            .map(|(c, _)| c.name.as_str())
                            .collect::<Vec<_>>()
                            .join("、");
                        Ok(if names.is_empty() {
                            "尚未绑定".into()
                        } else {
                            names.into()
                        })
                    }
                    _ => bail!("未知渠道变量 <channel.{field}>"),
                }
            }
            Some(("bot", "name")) => {
                let ch = self.channel.context("缺少渠道上下文")?;
                Ok(json!(ch.shared_bot_name(self.config)).into())
            }
            Some(("wechat_bot", "name")) => Ok(self.wechat_bot_name().into()),
            Some(("wechat_bot", "qr")) => Ok(FieldValue::Attachment(wechat_qr_path(self.config))),
            Some(("session", field)) => match field {
                "backend" => Ok(self.config.backend_name().into()),
                "tier" => {
                    let tier = self
                        .channel
                        .and_then(|ch| self.state.tiers.get(&ch.id))
                        .map(String::as_str);
                    Ok(ModelTiers::effective_tier_label(tier, &self.config.default_tier).into())
                }
                "id" => {
                    if let Some(id) = self.session_id_override {
                        return Ok(id.into());
                    }
                    let ch = self.channel.context("缺少会话渠道上下文")?;
                    let id = self
                        .state
                        .bindings
                        .get(&ch.id)
                        .map(String::as_str)
                        .unwrap_or("尚未创建");
                    Ok(id.into())
                }
                "attachments" => Ok(json!(
                    self.attachments
                        .context("缺少 <session.attachments>")?
                        .to_string()
                )
                .into()),
                _ => bail!("未知会话变量 <session.{field}>"),
            },
            Some(("run", "id")) => {
                Ok(json!(self.run_id.context("缺少 <run.id>")?.to_string()).into())
            }
            _ => bail!("未知模板变量 <{var}>"),
        }
    }
}

fn wechat_qr_path(config: &Config) -> Option<String> {
    if !config.wechat.qr_image.is_empty() {
        let p = config.state_dir.join(&config.wechat.qr_image);
        if p.is_file() {
            return Some(p.to_string_lossy().into_owned());
        }
    }
    ["png", "jpg", "jpeg"]
        .into_iter()
        .map(|ext| config.state_dir.join(format!("wechat-contact-qr.{ext}")))
        .find(|p| p.is_file())
        .map(|p| p.to_string_lossy().into_owned())
}

enum ModelCmd {
    Show,
    Reset,
    Set(&'static str),
}

fn parse_model_arg(arg: &str) -> Option<ModelCmd> {
    if matches!(
        arg.to_ascii_lowercase().as_str(),
        "default" | "reset" | "默认"
    ) {
        return Some(ModelCmd::Reset);
    }
    ModelTiers::normalize_tier(arg).map(ModelCmd::Set)
}

fn parse_model_command(command: &str) -> Option<ModelCmd> {
    let trimmed = command.trim();
    for prefix in ["/model", "/m"] {
        if trimmed.len() >= prefix.len()
            && trimmed.is_char_boundary(prefix.len())
            && trimmed[..prefix.len()].eq_ignore_ascii_case(prefix)
        {
            let rest = &trimmed[prefix.len()..];
            if rest.is_empty() {
                return Some(ModelCmd::Show);
            }
            if rest.starts_with(char::is_whitespace) {
                let arg = rest.trim();
                if arg.is_empty() {
                    return Some(ModelCmd::Show);
                }
                return Some(parse_model_arg(arg).unwrap_or(ModelCmd::Show));
            }
            // Allow no-space shorthand (e.g. /m快速, /m深度, /mflash, /model默认)
            // only when the suffix is a valid tier/reset alias so unrelated /m* words don't collide.
            if let Some(cmd) = parse_model_arg(rest) {
                return Some(cmd);
            }
        }
    }
    None
}

fn parts_to_effects(target: &str, parts: Vec<OutboundPart>) -> Vec<Effect> {
    parts
        .into_iter()
        .map(|part| match part {
            OutboundPart::Text(content) => Effect::Notice {
                target: target.into(),
                content,
            },
            OutboundPart::Attachment(path) => Effect::Attachment {
                target: target.into(),
                path,
            },
        })
        .collect()
}

pub struct Service {
    pub config: Config,
    pub state: State,
    pub templates: Templates,
    pub sessions: Sessions,
    // The original batch belongs to the outstanding steer until acknowledged.
    pending_steers: BTreeMap<u64, Batch>,
    state_dirty: bool,
}

impl Service {
    pub fn new(config: Config, state: State) -> Result<Self> {
        let templates = Templates::new(&config.templates)?;
        Ok(Self {
            config,
            state,
            templates,
            sessions: Sessions::default(),
            pending_steers: BTreeMap::new(),
            state_dirty: false,
        })
    }

    pub fn take_state_dirty(&mut self) -> bool {
        std::mem::take(&mut self.state_dirty)
    }

    pub(crate) fn material_sources(&self, id: &str) -> Vec<String> {
        self.config.material_sources_for(id)
    }

    fn scope(&self) -> Scope<'_> {
        Scope::new(&self.config, &self.state)
    }

    fn scope_for(&self, id: &str) -> Scope<'_> {
        if let Some((contact, ch)) = self.config.channel(id) {
            self.scope().with_channel(contact, ch)
        } else {
            self.scope()
        }
    }

    fn render_effects(&self, target: &str, key: &str, scope: &Scope<'_>) -> Result<Vec<Effect>> {
        let parts = self
            .templates
            .render_outbound_with(key, |var| scope.resolve(var))?;
        Ok(parts_to_effects(target, parts))
    }

    fn guide(&self, target: &str) -> Result<Vec<Effect>> {
        let bound = self.config.bound_channels_for(target).next().is_some();
        let is_wecom = self
            .config
            .channel(target)
            .is_some_and(|(_, ch)| ch.platform == Platform::WeCom);
        let key = if is_wecom {
            "usage_wecom"
        } else if bound {
            "usage_ilink_bound"
        } else {
            "usage_ilink"
        };
        let scope = self.scope_for(target).with_bound(bound);
        self.render_effects(target, key, &scope)
    }

    pub fn welcome(&mut self, id: &str) -> Result<Vec<Effect>> {
        let route = self.config.route(id, "", false)?;
        ensure!(!route.is_group, "只有私聊可以问候");
        if route.session_id != id {
            return Ok(vec![]);
        }
        if self.templates.render("welcome", &[])?.trim().is_empty() {
            return self.guide(&route.reply_to);
        }
        let action = self.sessions.welcome(id, &route.reply_to);
        self.action(action)
    }

    fn binding_guide(&self, id: &str, redirect: bool) -> Result<Vec<Effect>> {
        let is_ilink = self
            .config
            .channel(id)
            .is_some_and(|(_, ch)| ch.platform == Platform::ILink);
        let key = if !is_ilink {
            "bind_channel"
        } else if redirect {
            "bind_redirect"
        } else {
            "bind_guide"
        };
        let scope = self.scope_for(id).with_bound(false);
        self.render_effects(id, key, &scope)
    }

    fn inspect(
        &self,
        contact: &Contact,
        ch: &Channel,
        command: &str,
    ) -> Result<Option<Vec<OutboundPart>>> {
        let t = &self.templates;
        let scope = self.scope().with_channel(contact, ch);
        let result = match command {
            "/help" => t.render_outbound_with("command_help", |v| scope.resolve(v))?,
            "/clear" => t.render_outbound_with("clear_private", |v| scope.resolve(v))?,
            "/whoami" => t.render_outbound_with("command_identity", |v| scope.resolve(v))?,
            "/status" => {
                let mut parts = t.render_outbound_with("status_source", |v| scope.resolve(v))?;
                if ch.platform == Platform::ILink
                    && self.config.bound_channels_for(&ch.id).next().is_none()
                {
                    let separate = t
                        .body("status_unbound")
                        .is_some_and(|b| b.trim_start().starts_with("<message.split>"));
                    let extra = t.render_outbound_with("status_unbound", |v| scope.resolve(v))?;
                    if !extra.is_empty() {
                        if !separate
                            && extra.len() == 1
                            && let [OutboundPart::Text(suffix)] = extra.as_slice()
                            && let Some(OutboundPart::Text(last)) = parts.last_mut()
                        {
                            last.push('\n');
                            last.push_str(suffix);
                        } else {
                            parts.extend(extra);
                        }
                    }
                }
                parts
            }
            "/prompt" => {
                // Only the role and the channel's own text are visible to the sender.
                let kind = if contact.is_group() {
                    SessionKind::Group
                } else {
                    SessionKind::Private
                };
                let visible = prompt::expand_visible_prompt(&self.config, &ch.session, kind);
                let scope = scope.with_content(&visible);
                t.render_outbound_with("prompt_current", |v| scope.resolve(v))?
            }
            _ => return Ok(None),
        };
        Ok(Some(result))
    }

    // Trigger classification precedes formatting: forwarded text and quotes
    // cannot become commands simply because a template contains a slash.
    pub fn ingest(&mut self, mut message: Message, now: u64) -> Result<Vec<Effect>> {
        let id = message.source_id.clone();
        let (contact, ch) = self.config.channel(&id).context("未知入口")?;
        let is_group = contact.is_group();
        let platform = ch.platform;
        let uses_session = ch.session.enabled;
        let prefix = ch.effective_prefix(&self.config).to_owned();
        if message.sender.name.is_empty() {
            if let Some((sender_contact, _)) = self.config.channel(&message.sender.id)
                && !sender_contact.is_group()
            {
                message.sender.name = sender_contact.name.clone();
            } else if !is_group {
                message.sender.name = contact.name.clone();
            }
        }
        let command = match message.items.as_slice() {
            [MessageItem::Text { text }] => text.trim().to_owned(),
            _ => String::new(),
        };
        let route = ch.route(contact, &self.config, &message.sender.id, true);
        if !is_group && platform == Platform::WeChat && !uses_session {
            if command == "/clear" {
                self.sessions.clear(&id, &[]);
            } else if let Some(target) = command.strip_prefix("/bind ") {
                let target = target.trim();
                let contact_id = self
                    .config
                    .channel(&id)
                    .map(|(c, _)| c.id.clone())
                    .context("未知入口")?;
                let valid = self.config.channel(target).is_some_and(|(tc, tch)| {
                    tc.id == contact_id && tch.platform.accepts_materials()
                });
                ensure!(valid, "无效的绑定目标");
                let ch_mut = self.config.channel_mut(&id).unwrap();
                ch_mut.merge_into = target.into();
                ch_mut.merge_enabled = true;
            } else if !route.session_id.is_empty() {
                self.sessions.stage_material(message, now, false);
            }
            return Ok(vec![]);
        }
        if !is_group && platform == Platform::ILink && command.split_whitespace().next() == Some("/bind") {
            return self.binding_guide(&id, command != "/bind");
        }
        if route.session_id.is_empty() {
            return Ok(vec![]);
        }
        if is_group && platform == Platform::WeChat && command != "/new" {
            let explicit = match message.items.first_mut() {
                Some(MessageItem::Text { text }) if text.starts_with(&prefix) => {
                    *text = text[prefix.len()..].trim_start().to_owned();
                    true
                }
                _ => false,
            };
            if !explicit {
                self.sessions.stage_group_message(message, now);
                return Ok(vec![]);
            }
        }
        let bound = self.material_sources(&id);
        if command == "/new" {
            let interrupt = self.sessions.reset(&id, &bound).map(|r| r.id);
            if let Some(run_id) = interrupt {
                self.pending_steers.remove(&run_id);
            }
            let archive = self.state.bindings.remove(&id);
            let mut output = vec![Effect::Reset {
                source_id: id.clone(),
                interrupt,
                archive,
            }];
            if !is_group {
                output.extend(self.welcome(&id)?)
            }
            return Ok(output);
        }
        if !is_group && command.split_whitespace().next() == Some("/bind") {
            return self.binding_guide(&route.reply_to, command != "/bind");
        }
        if !is_group && let Some(cmd) = parse_model_command(&command) {
            match cmd {
                ModelCmd::Show => {
                    let scope = self.scope_for(&id);
                    return self.render_effects(&route.reply_to, "model_usage", &scope);
                }
                ModelCmd::Reset => {
                    self.state.tiers.remove(&id);
                    self.state_dirty = true;
                    let scope = self.scope_for(&id);
                    return self.render_effects(&route.reply_to, "model_switched", &scope);
                }
                ModelCmd::Set(tier) => {
                    self.state.tiers.insert(id.clone(), tier.to_owned());
                    self.state_dirty = true;
                    let scope = self.scope_for(&id);
                    return self.render_effects(&route.reply_to, "model_switched", &scope);
                }
            }
        }
        if command == "/clear" && !is_group {
            self.sessions.clear(&id, &bound);
            let is_ilink = self
                .config
                .channel(&route.reply_to)
                .is_some_and(|(_, ch)| ch.platform == Platform::ILink);
            let key = if is_ilink {
                "clear_ilink"
            } else {
                "clear_wecom"
            };
            let scope = self.scope_for(&route.reply_to);
            return self.render_effects(&route.reply_to, key, &scope);
        }
        if command.starts_with('/') && !(is_group && platform == Platform::WeChat) {
            let (contact, ch) = self.config.channel(&id).context("未知入口")?;
            let parts = match self.inspect(contact, ch, &command)? {
                Some(replies) => replies,
                None => {
                    let scope = self.scope().with_channel(contact, ch);
                    self.templates
                        .render_outbound_with("command_unknown", |v| scope.resolve(v))?
                }
            };
            return Ok(parts_to_effects(&route.reply_to, parts));
        }
        if !message.has_instruction() {
            if !is_group {
                self.sessions.stage_material(message, now, true);
            }
            return Ok(vec![]);
        }
        let action = self.sessions.request(message, &bound, &route.reply_to);
        self.action(action)
    }

    pub(crate) fn action(&mut self, action: Action) -> Result<Vec<Effect>> {
        let effect = match action {
            Action::None => return Ok(vec![]),
            Action::Queued => Effect::Queued,
            Action::Start(run, batch) => {
                let group = self
                    .config
                    .channel(&run.source_id)
                    .context("会话入口已移除")?
                    .0
                    .is_group();
                let input = if !group && batch.request.is_none() {
                    AgentRequest {
                        prompt: self.templates.render("welcome", &[])?,
                        images: vec![],
                    }
                } else {
                    prompt::build_agent_request(&batch, group, &self.templates)?
                };
                Effect::Start { run, input }
            }
            Action::Steer(run, batch) => {
                let group = self
                    .config
                    .channel(&run.source_id)
                    .context("会话入口已移除")?
                    .0
                    .is_group();
                let input = prompt::build_agent_request(&batch, group, &self.templates)?;
                self.pending_steers.insert(run.id, batch);
                Effect::Steer { run, input }
            }
            Action::Remind { source_id, count } => {
                let target = self.config.route(&source_id, "", false)?.reply_to;
                let scope = self.scope_for(&source_id).with_attachments(count);
                return self.render_effects(&target, "attachment_reminder", &scope);
            }
            Action::Idle(id) => {
                let route = self.config.route(&id, "", false)?;
                // Keep the context for an explicit request when this outlet is muted.
                if self
                    .config
                    .channel(&route.reply_to)
                    .is_some_and(|(_, ch)| !ch.allows_notifications())
                {
                    return Ok(vec![]);
                }
                let review = self.sessions.review(&id, &route.reply_to);
                return self.action(review);
            }
        };
        Ok(vec![effect])
    }

    pub fn tick(&mut self, now: u64) -> Result<Vec<Effect>> {
        let mut effects = vec![];
        for action in self.sessions.tick(now) {
            effects.extend(self.action(action)?);
        }
        Ok(effects)
    }

    pub fn steered(&mut self, id: &str, run_id: u64, status: SteerResult) -> Result<Vec<Effect>> {
        if self.sessions.active_run(id).is_none_or(|r| r.id != run_id) {
            return Ok(vec![]);
        }
        let Some(batch) = self.pending_steers.remove(&run_id) else {
            return Ok(vec![]);
        };
        let next = self.sessions.steered(id, run_id, batch, status);
        let mut output = self.action(next)?;
        if status == SteerResult::Unknown {
            output.insert(0, Effect::Unconfirmed { run_id })
        }
        Ok(output)
    }

    pub fn progress(&self, id: &str, run_id: u64, text: &str) -> Result<Vec<Effect>> {
        let Some(run) = self
            .sessions
            .receiving(id, run_id)
            .filter(|r| !r.requester.is_empty())
        else {
            return Ok(vec![]);
        };
        let (contact, ch) = self.config.channel(id).context("未找到入口")?;
        let key = if contact.is_group() {
            "group_progress"
        } else {
            "private_progress"
        };
        let scope = self
            .scope()
            .with_channel(contact, ch)
            .with_run(run_id)
            .with_content(text);
        self.render_effects(&run.reply_to, key, &scope)
    }

    pub fn copy_failed(&self, recipient: &str, reason: &str) -> Result<Vec<OutboundPart>> {
        let scope = self.scope().with_recipient(recipient).with_reason(reason);
        self.templates
            .render_outbound_with("cc_failed", |v| scope.resolve(v))
    }

    pub fn empty_reply(&mut self, id: &str, run_id: u64) -> Result<Vec<Effect>> {
        let Some(run) = self.sessions.receiving(id, run_id) else {
            return Ok(vec![]);
        };
        let mut output = vec![];
        if run.requester.is_empty()
            && self
                .config
                .channel(id)
                .is_some_and(|(c, _)| !c.is_group())
        {
            output.extend(self.guide(&run.reply_to)?);
        } else {
            let scope = self.scope_for(id);
            output.extend(self.render_effects(&run.reply_to, "no_model_text", &scope)?);
        }
        let next = self.sessions.finish(id, run_id);
        output.extend(self.action(next)?);
        Ok(output)
    }

    pub fn failed(&mut self, id: &str, run_id: u64, reason: &str) -> Result<Vec<Effect>> {
        let Some(run) = self.sessions.receiving(id, run_id) else {
            return Ok(vec![]);
        };
        let mut output = vec![Effect::Failed {
            run_id,
            reason: reason.into(),
        }];
        if run.requester.is_empty()
            && self
                .config
                .channel(id)
                .is_some_and(|(c, _)| !c.is_group())
        {
            output.extend(self.guide(&run.reply_to)?);
        }
        let next = self.sessions.finish(id, run_id);
        output.extend(self.action(next)?);
        Ok(output)
    }

    pub fn complete(
        &mut self,
        id: &str,
        run_id: u64,
        native_id: &str,
        output: &str,
    ) -> Result<Vec<Effect>> {
        let Some(run) = self.sessions.receiving(id, run_id) else {
            return Ok(vec![]);
        };
        ensure!(!native_id.is_empty(), "缺少实际模型会话 ID");
        self.state.bindings.insert(id.into(), native_id.into());
        let mut plan = delivery::plan(&self.config, &run.reply_to, native_id, output);
        let mut effects = vec![];
        if run.requester.is_empty()
            && self
                .config
                .channel(id)
                .is_some_and(|(c, _)| !c.is_group())
        {
            // The usage guide comes first. A greeting cannot produce a copy or an attachment.
            effects.extend(self.guide(&run.reply_to)?);
            plan.deliveries.retain(|item| item.kind == Kind::Reply);
            plan.copy_failures.clear();
        }
        let copy_failures = std::mem::take(&mut plan.copy_failures);
        let reply_to = run.reply_to.clone();
        let plan = self.frame(id, run_id, plan)?;
        if !plan.deliveries.is_empty() || !plan.errors.is_empty() {
            effects.push(Effect::Deliver { plan });
        }
        for failure in copy_failures {
            let parts = self.copy_failed(&failure.recipient, &failure.reason)?;
            effects.extend(parts_to_effects(&reply_to, parts));
        }
        let next = self.sessions.finish(id, run_id);
        effects.extend(self.action(next)?);
        Ok(effects)
    }

    pub fn virtual_plan(&self, virtual_id: &str, native_id: &str, output: &str) -> Result<Plan> {
        ensure!(!native_id.is_empty(), "虚拟会话缺少源对话 ID");
        let vc = self
            .config
            .virtual_channel(virtual_id)
            .with_context(|| format!("未配置虚拟会话 {virtual_id}"))?;
        ensure!(vc.session.enabled, "虚拟会话 {} 未启用", vc.name);
        self.frame(
            virtual_id,
            0,
            delivery::plan_virtual(&self.config, vc, native_id, output),
        )
    }

    fn frame(&self, channel_id: &str, run_id: u64, mut plan: Plan) -> Result<Plan> {
        let (is_group, base_scope) = if let Some(vc) = self.config.virtual_channel(channel_id) {
            (
                false,
                self.scope()
                    .with_contact_name(&vc.name)
                    .with_contact_icon(vc.display_icon())
                    .with_run(run_id),
            )
        } else {
            let (contact, ch) = self.config.channel(channel_id).context("未配置入口")?;
            (
                contact.is_group(),
                self.scope().with_channel(contact, ch).with_run(run_id),
            )
        };
        let mut deliveries = Vec::new();
        for item in plan.deliveries {
            let key = match item.kind {
                Kind::Reply if is_group => "group_reply",
                Kind::Reply => "private_reply",
                Kind::Copy => "cc_message",
                Kind::File | Kind::Image => {
                    deliveries.push(item);
                    continue;
                }
            };
            let max_bytes = self
                .config
                .channel(&item.target)
                .map_or(Platform::ILink.max_text_bytes(), |(_, ch)| {
                    ch.platform.max_text_bytes()
                });
            let item_scope = base_scope
                .with_recipient(&item.recipient)
                .with_session_id(item.source_session_id.as_deref().unwrap_or_default());
            for segment in self.templates.split_segments(key)? {
                if segment.is_empty() {
                    continue;
                }
                if segment.contains("<content>") {
                    let framed = |body: &str| {
                        let scope = item_scope.with_content(body);
                        self.templates
                            .render_text_segment_with(key, segment, |v| scope.resolve(v))
                    };
                    let header = framed("x")?.len() - 1;
                    ensure!(
                        header <= max_bytes.saturating_sub(4),
                        "模板 {key} 的固定内容过长"
                    );
                    for part in delivery::split_text(&item.content, max_bytes - header) {
                        let mut chunk = item.clone();
                        chunk.content = framed(&part)?;
                        deliveries.push(chunk);
                    }
                } else {
                    let scope = item_scope.with_content("");
                    for rendered in self
                        .templates
                        .render_segment_with(key, segment, |v| scope.resolve(v))?
                    {
                        push_outbound_delivery(&mut deliveries, &item, rendered, max_bytes);
                    }
                }
            }
        }
        plan.deliveries = deliveries;
        Ok(plan)
    }
}

fn push_outbound_delivery(
    out: &mut Vec<Delivery>,
    base: &Delivery,
    part: OutboundPart,
    max_bytes: usize,
) {
    match part {
        OutboundPart::Text(text) => {
            for chunk_text in delivery::split_text(&text, max_bytes) {
                let mut chunk = base.clone();
                chunk.content = chunk_text;
                out.push(chunk);
            }
        }
        OutboundPart::Attachment(path) => {
            let mut chunk = base.clone();
            chunk.kind = delivery::file_kind(&path);
            chunk.content = path;
            out.push(chunk);
        }
    }
}
