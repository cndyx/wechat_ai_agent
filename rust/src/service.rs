//! Deterministic relay. Network transports execute the effects, the preview
//! command only prints them. All conversation mutations go through Sessions.
use crate::{
    agents::AgentRequest,
    config::{BASE_REF, BRIEFING, Config, Source, SourceKind},
    delivery::{self, Kind, Plan},
    message::{Message, MessageItem},
    routing::resolve,
    session::{Action, Batch, Run, Sessions, SteerResult},
    state::State,
    templates::Templates,
};
use anyhow::{Context, Result, ensure};
use serde::Serialize;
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
    ContactImage {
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
    Command {
        source_id: String,
        command: String,
    },
    Unconfirmed {
        run_id: u64,
    },
    Failed {
        run_id: u64,
        reason: String,
    },
}

pub struct Service {
    pub config: Config,
    pub state: State,
    pub templates: Templates,
    pub sessions: Sessions,
    pub wechat_bot_name: String,
    // The original batch belongs to the outstanding steer until acknowledged.
    pending_steers: BTreeMap<u64, Batch>,
}

impl Service {
    pub fn new(config: Config, state: State) -> Result<Self> {
        let templates = Templates::from_config(&config)?;
        Ok(Self {
            config,
            state,
            templates,
            sessions: Sessions::default(),
            wechat_bot_name: String::new(),
            pending_steers: BTreeMap::new(),
        })
    }

    fn bound_sources(&self, id: &str) -> impl Iterator<Item = &Source> {
        self.config
            .sources
            .iter()
            .filter(move |s| s.materials_to == id && !s.uses_codex())
    }

    pub(crate) fn material_sources(&self, id: &str) -> Vec<String> {
        self.bound_sources(id)
            .filter(|s| s.merges_materials())
            .map(|s| s.id.clone())
            .collect()
    }

    fn bot_name(&self, bound: bool) -> &str {
        if !self.wechat_bot_name.is_empty() {
            return &self.wechat_bot_name;
        }
        if bound {
            "已绑定的个人微信私聊"
        } else {
            "已接入的个人微信私聊"
        }
    }

    fn guide(&self, target: &str) -> Result<Effect> {
        let bound = self.bound_sources(target).next().is_some();
        let key = if target.starts_with("wecom:") {
            "usage_wecom"
        } else if bound {
            "usage_ilink_bound"
        } else {
            "usage_ilink"
        };
        Ok(Effect::Notice {
            target: target.into(),
            content: self
                .templates
                .render(key, &[("wechat_bot.name", self.bot_name(bound))])?,
        })
    }

    pub fn welcome(&mut self, id: &str) -> Result<Vec<Effect>> {
        let route = resolve(&self.config, id, "", false)?;
        ensure!(
            matches!(
                route.kind,
                SourceKind::ILink | SourceKind::WeComPrivate | SourceKind::Personal
            ),
            "只有私聊可以问候"
        );
        if route.source_id != id {
            return Ok(vec![]);
        }
        if self.templates.render("welcome", &[])?.trim().is_empty() {
            return Ok(vec![self.guide(&route.reply_to)?]);
        }
        let action = self.sessions.welcome(id, &route.reply_to);
        self.action(action)
    }

    fn binding_guide(&self, id: &str, redirect: bool) -> Result<Vec<Effect>> {
        let bot = self.bot_name(false);
        let notice = |content| Effect::Notice {
            target: id.into(),
            content,
        };
        if !id.starts_with("ilink:") {
            return Ok(vec![notice(self.templates.render("bind_channel", &[])?)]);
        }
        if redirect {
            return Ok(vec![notice(
                self.templates
                    .render("bind_redirect", &[("wechat_bot.name", bot)])?,
            )]);
        }
        let guide = self.templates.render(
            "bind_guide",
            &[("wechat_bot.name", bot), ("wechat_bot.qr", "")],
        )?;
        let command = self
            .templates
            .render("bind_command", &[("source.id", id)])?;
        let mut result = vec![notice(guide), notice(command)];
        if self.templates.uses("bind_guide", "wechat_bot.qr")
            && let Some(image) = self.contact_image(id)
        {
            result.push(image);
        }
        Ok(result)
    }

    pub(crate) fn contact_image(&self, id: &str) -> Option<Effect> {
        let path = ["png", "jpg", "jpeg"]
            .into_iter()
            .map(|ext| {
                self.config
                    .state_dir
                    .join(format!("wechat-contact-qr.{ext}"))
            })
            .find(|p| p.is_file())?;
        Some(Effect::ContactImage {
            target: id.into(),
            path: path.to_string_lossy().into_owned(),
        })
    }

    fn inspect(&self, source: &Source, command: &str) -> Result<Option<String>> {
        let t = &self.templates;
        let reference = |s: &Source| t.render("source_ref", &[("source.id", &s.id)]);
        let result = match command {
            "/help" => t.render("command_help", &[])?,
            "/clear" => t.render("clear_private", &[])?,
            "/whoami" => {
                let names = self
                    .bound_sources(&source.id)
                    .map(|s| s.label.as_str())
                    .collect::<Vec<_>>()
                    .join("、");
                let names = if names.is_empty() {
                    "尚未绑定"
                } else {
                    &names
                };
                t.render(
                    "command_identity",
                    &[("source.id", &source.id), ("binding.names", names)],
                )?
            }
            "/status" => {
                let mut text = t.render(
                    "status_source",
                    &[
                        ("source.name", &source.label),
                        ("source.reference", &reference(source)?),
                        ("source.role", &source.role_name()),
                        ("session.backend", self.config.backend_name()),
                        (
                            "session.native_id",
                            self.state
                                .bindings
                                .get(&source.id)
                                .map(String::as_str)
                                .unwrap_or("尚未创建"),
                        ),
                    ],
                )?;
                if source.kind() == SourceKind::ILink
                    && self.bound_sources(&source.id).next().is_none()
                {
                    let suffix = t.render("status_unbound", &[])?;
                    if !suffix.is_empty() {
                        text.push('\n');
                        text.push_str(&suffix);
                    }
                }
                text
            }
            "/prompt" => {
                // Only the role and the source's own text are visible to the sender.
                let visible = source
                    .base_pattern()?
                    .replace(BASE_REF, source.effective_role(&self.config)?);
                t.render(
                    "prompt_current",
                    &[
                        ("source.name", &source.label),
                        ("source.reference", &reference(source)?),
                        ("prompt.content", visible.trim_matches('\n')),
                    ],
                )?
            }
            "/sources" => self
                .config
                .sources
                .iter()
                .map(|s| {
                    t.render(
                        "source_item",
                        &[
                            ("source.name", &s.label),
                            ("source.reference", &reference(s)?),
                        ],
                    )
                })
                .collect::<Result<Vec<_>>>()?
                .join("\n\n"),
            _ => return Ok(None),
        };
        Ok(Some(result))
    }

    // Trigger classification precedes formatting: forwarded text and quotes
    // cannot become commands simply because a template contains a slash.
    pub fn ingest(&mut self, mut message: Message, now: u64) -> Result<Vec<Effect>> {
        let id = message.source_id.clone();
        let source = self.config.source(&id).context("未知入口")?;
        let kind = source.kind();
        ensure!(kind != SourceKind::Briefing, "简报入口不接受聊天消息");
        if message.sender.name.is_empty() {
            if let Some(person) = self
                .config
                .source(&message.sender.id)
                .filter(|s| s.kind() == SourceKind::Personal)
            {
                message.sender.name = person.label.clone();
            } else if kind == SourceKind::ILink && source.label.ends_with(" iLink") {
                message.sender.name = source.label.trim_end_matches(" iLink").into();
            }
        }
        let command = match message.items.as_slice() {
            [MessageItem::Text { text }] => text.trim().to_owned(),
            _ => String::new(),
        };
        let route = resolve(&self.config, &id, &message.sender.id, true)?;
        if kind == SourceKind::Personal && !source.uses_codex() {
            if command == "/clear" {
                self.sessions.clear(&id, &[]);
            } else if let Some(target) = command.strip_prefix("/bind ") {
                let target = target.trim();
                ensure!(
                    self.config
                        .source(target)
                        .is_some_and(|target| source.can_link(target)),
                    "无效的绑定目标"
                );
                self.config
                    .sources
                    .iter_mut()
                    .find(|s| s.id == id)
                    .unwrap()
                    .materials_to = target.into();
            } else if !route.source_id.is_empty() {
                self.sessions.stage_material(message, now, false);
            }
            return Ok(vec![]);
        }
        if route.source_id.is_empty() {
            return Ok(vec![]);
        }
        if kind == SourceKind::WeChatGroup && command != "/new" {
            let explicit = match message.items.first_mut() {
                Some(MessageItem::Text { text }) if text.starts_with(&source.prefix) => {
                    *text = text[source.prefix.len()..].trim_start().to_owned();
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
            if !kind.is_group() {
                output.extend(self.welcome(&id)?)
            }
            return Ok(output);
        }
        if !kind.is_group() && command.split_whitespace().next() == Some("/bind") {
            return self.binding_guide(&route.reply_to, command != "/bind");
        }
        if command == "/clear" && !kind.is_group() {
            self.sessions.clear(&id, &bound);
            let key = if route.reply_to.starts_with("ilink:") {
                "clear_ilink"
            } else {
                "clear_wecom"
            };
            return Ok(vec![Effect::Notice {
                target: route.reply_to,
                content: self.templates.render(key, &[])?,
            }]);
        }
        if command.starts_with('/') && kind != SourceKind::WeChatGroup {
            if let Some(content) = self.inspect(source, &command)? {
                return Ok(vec![Effect::Notice {
                    target: route.reply_to,
                    content,
                }]);
            }
            return Ok(vec![Effect::Command {
                source_id: id,
                command,
            }]);
        }
        if !message.has_instruction() {
            if !kind.is_group() {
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
                    .source(&run.source_id)
                    .context("会话入口已移除")?
                    .kind()
                    .is_group();
                let input = if !group && batch.request.is_none() {
                    AgentRequest {
                        prompt: self.templates.render("welcome", &[])?,
                        images: vec![],
                    }
                } else {
                    self.templates.render_batch(&batch, group)?
                };
                Effect::Start { run, input }
            }
            Action::Steer(run, batch) => {
                let group = self
                    .config
                    .source(&run.source_id)
                    .context("会话入口已移除")?
                    .kind()
                    .is_group();
                let input = self.templates.render_batch(&batch, group)?;
                self.pending_steers.insert(run.id, batch);
                Effect::Steer { run, input }
            }
            Action::Remind { source_id, count } => {
                let content = self.templates.render(
                    "attachment_reminder",
                    &[("session.attachment_count", &count.to_string())],
                )?;
                if content.is_empty() {
                    return Ok(vec![]);
                }
                Effect::Notice {
                    target: resolve(&self.config, &source_id, "", false)?.reply_to,
                    content,
                }
            }
            Action::Idle(id) => {
                let route = resolve(&self.config, &id, "", false)?;
                // Keep the context for an explicit request when this outlet is muted.
                if self
                    .config
                    .source(&route.reply_to)
                    .is_some_and(|s| !s.allows_notifications())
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
        let source = self.config.source(id).context("未找到来源")?;
        let key = if matches!(source.kind(), SourceKind::ILink | SourceKind::Personal) {
            "ilink_progress"
        } else {
            "wecom_progress"
        };
        let content = self.templates.render(
            key,
            &[
                ("progress.content", text),
                ("run.id", &run_id.to_string()),
                ("source.name", &source.label),
            ],
        )?;
        Ok(if content.is_empty() {
            vec![]
        } else {
            vec![Effect::Notice {
                target: run.reply_to.clone(),
                content,
            }]
        })
    }

    pub fn failed(&mut self, id: &str, run_id: u64, reason: &str) -> Result<Vec<Effect>> {
        let Some(run) = self.sessions.receiving(id, run_id) else {
            return Ok(vec![]);
        };
        let mut output = vec![Effect::Failed {
            run_id,
            reason: reason.into(),
        }];
        if run.requester.is_empty() && self.config.source(id).is_some_and(|s| !s.kind().is_group())
        {
            output.push(self.guide(&run.reply_to)?);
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
        if run.requester.is_empty() && self.config.source(id).is_some_and(|s| !s.kind().is_group())
        {
            // The usage guide comes first. A greeting cannot produce a copy or an attachment.
            effects.push(self.guide(&run.reply_to)?);
            plan.deliveries.retain(|item| item.kind == Kind::Reply);
        }
        let plan = self.frame(id, run_id, plan)?;
        if !plan.deliveries.is_empty() || !plan.errors.is_empty() {
            effects.push(Effect::Deliver { plan });
        }
        let next = self.sessions.finish(id, run_id);
        effects.extend(self.action(next)?);
        Ok(effects)
    }

    pub fn briefing_plan(&self, native_id: &str, output: &str) -> Result<Plan> {
        ensure!(!native_id.is_empty(), "简报缺少源对话 ID");
        self.frame(
            BRIEFING,
            0,
            delivery::briefing(&self.config, native_id, output),
        )
    }

    fn frame(&self, source_id: &str, run_id: u64, mut plan: Plan) -> Result<Plan> {
        let source = self.config.source(source_id).context("未配置入口")?;
        let mut deliveries = Vec::new();
        for mut item in plan.deliveries {
            let (key, field) = match item.kind {
                Kind::Reply
                    if matches!(source.kind(), SourceKind::ILink | SourceKind::Personal) =>
                {
                    ("ilink_reply", "reply.content")
                }
                Kind::Reply => ("wecom_reply", "reply.content"),
                Kind::Copy => ("cc_message", "copy.content"),
                Kind::Briefing => ("daily_report", "briefing.content"),
                Kind::File | Kind::Image => {
                    deliveries.push(item);
                    continue;
                }
            };
            let sender = source.label.strip_suffix(" iLink").unwrap_or(&source.label);
            let framed = |body: &str| {
                self.templates.render(
                    key,
                    &[
                        (field, body),
                        ("recipient.name", &item.recipient),
                        (
                            "source.name",
                            if item.kind == Kind::Copy {
                                sender
                            } else {
                                &source.label
                            },
                        ),
                        ("run.id", &run_id.to_string()),
                        (
                            "session.native_id",
                            item.source_session_id.as_deref().unwrap_or_default(),
                        ),
                    ],
                )
            };
            let header = framed("x")?.len() - 1;
            ensure!(header <= 1796, "模板 {key} 的固定内容过长");
            let content = delivery::channel_text(&item.content, &self.templates)?;
            for part in delivery::split_text(&content, 1800 - header) {
                let mut chunk = item.clone();
                chunk.content = framed(&part)?;
                deliveries.push(chunk);
            }
            if item.kind == Kind::Briefing {
                let footer = self.templates.render("daily_footer", &[])?;
                if !footer.is_empty() {
                    item.content = footer;
                    deliveries.push(item);
                }
            }
        }
        plan.deliveries = deliveries;
        Ok(plan)
    }
}
