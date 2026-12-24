//! Single-pass expansion. Only the template is scanned; message data is never
//! evaluated again. A JSON row uses unquoted placeholders for typed values.
use crate::{
    agents::AgentRequest,
    config::{BASE_REF, Config, Source, SourceKind},
    message::{Message, MessageItem, Sender},
    session::Batch,
};
use anyhow::{Context, Result, bail, ensure};
use chrono::{DateTime, FixedOffset};
use regex::Regex;
use serde_json::{Value, json};
use std::{collections::BTreeMap, sync::LazyLock};

pub const DEFAULTS: &str = include_str!("defaults.yaml");
pub const OMIT_EMPTY_JSON: &str = "omit_empty_json";
static TOKEN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"<([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)>").unwrap());

pub struct Templates {
    text: BTreeMap<String, String>,
    omit_empty_json: bool,
}

const ACTIONS: &str = "[[FILE:文件的完整绝对路径]]\n[[CC:收件人姓名]]抄送内容[[/CC]]";

pub fn fields(name: &str) -> &'static [&'static str] {
    match name {
        "private_request" | "group_request" => &[
            "request.sender",
            "request.time",
            "request.source_id",
            "request.quote",
        ],
        "material" => &[
            "material.sender",
            "material.time",
            "material.source_id",
            "material.quote",
        ],
        "group_message" => &[
            "group_message.sender",
            "group_message.time",
            "group_message.source_id",
            "group_message.quote",
        ],
        "private_info" | "group_info" => &["channel.name", "channel.id", "source.name"],
        "image" => &["image.quality", "image.path"],
        "file" => &["file.name"],
        "cc_message" | "daily_report" => &["recipient.name", "source.name", "run.id"],
        _ => &[],
    }
}

pub fn required(name: &str) -> &'static [&'static str] {
    match name {
        "private_request" => &["request.content", "session.pending_materials"],
        "group_request" => &["request.content", "session.pending_group_messages"],
        "idle_request" => &["session.pending_group_messages"],
        "material" => &["material.content"],
        "group_message" => &["group_message.content"],
        "text" => &["item.text"],
        "voice" => &["voice.transcript"],
        "file" => &["file.path"],
        "image" => &["image.index"],
        "ilink_reply" | "wecom_reply" => &["reply.content"],
        "cc_message" => &["copy.content", "session.native_id"],
        "daily_report" => &["briefing.content", "session.native_id"],
        _ => &[],
    }
}

impl Templates {
    pub fn from_config(config: &Config) -> Result<Self> {
        Self::new(&config.added_prompts)
    }

    pub fn new(overrides: &BTreeMap<String, String>) -> Result<Self> {
        let mut text: BTreeMap<String, String> = serde_yaml_ng::from_str(DEFAULTS)?;
        let mut omit_empty_json = true;
        for (name, body) in overrides {
            if name == OMIT_EMPTY_JSON {
                omit_empty_json = body.parse().context("omit_empty_json 应为 true 或 false")?;
                continue;
            }
            let default = text
                .get(name)
                .with_context(|| format!("未知模板 {name}，请使用 2.0 模板"))?;
            for caps in TOKEN.captures_iter(body) {
                ensure!(
                    default.contains(&caps[0]) || fields(name).contains(&&caps[1]),
                    "{name} 不支持 {}",
                    &caps[0]
                );
            }
            let remainder = TOKEN.replace_all(body, "");
            ensure!(
                !remainder
                    .split('<')
                    .skip(1)
                    .any(|s| s.starts_with(|c: char| c.is_ascii_alphabetic())),
                "{name} 占位符应为 <对象.属性>"
            );
            for key in required(name) {
                ensure!(
                    body.matches(&format!("<{key}>")).count() == 1,
                    "{name} 应恰好包含一个 <{key}>"
                );
            }
            // Only rows in the template are interpreted. User strings stay strings.
            for line in body.lines().filter(|l| json_row(l)) {
                let probe = TOKEN.replace_all(line, "null");
                serde_json::from_str::<Value>(&probe)
                    .with_context(|| format!("{name} 的 JSON 行不完整"))?;
                ensure!(!line.contains("\"<"), "{name} 的 JSON 占位符无需引号");
            }
            text.insert(name.clone(), body.clone());
        }
        let templates = Self {
            text,
            omit_empty_json,
        };
        // Validate nested message rows before taking the first user's batch.
        let probe = Message::text("sample", "sample", "sample", "示例");
        let sample = Batch {
            request: Some(probe.clone()),
            materials: vec![probe.clone()],
            group_messages: vec![probe],
        };
        templates.render_batch(&sample, false)?;
        templates.render_batch(&sample, true)?;
        Ok(templates)
    }

    pub fn len(&self) -> usize {
        self.text.len()
    }
    pub fn is_empty(&self) -> bool {
        self.text.is_empty()
    }
    pub fn uses(&self, name: &str, field: &str) -> bool {
        self.text
            .get(name)
            .is_some_and(|body| body.contains(&format!("<{field}>")))
    }

    /// Use the shipped order and titles even when the text is overridden.
    pub fn catalog(&self) -> Vec<(&'static str, &'static str, &'static str, &str)> {
        let (mut group, mut title) = ("", "");
        let mut rows = Vec::new();
        for line in DEFAULTS.lines() {
            if let Some(s) = line.strip_prefix("# [").and_then(|s| s.strip_suffix(']')) {
                group = s;
            } else if let Some(s) = line.strip_prefix("# ") {
                title = s;
            } else if let Some(key) = line.strip_suffix(": |-").filter(|s| !s.starts_with(' ')) {
                rows.push((group, title, key, self.text[key].as_str()));
            }
        }
        rows
    }

    // Raw text substitution is also shared by the panel and outgoing messages.
    pub fn render(&self, name: &str, values: &[(&str, &str)]) -> Result<String> {
        self.expand(name, |key| {
            if matches!(name, "command_help" | "prompt_usage") && key.starts_with("role.") {
                return Ok(json!(format!("<{key}>")));
            }
            let v = values
                .iter()
                .find(|(k, _)| *k == key)
                .with_context(|| format!("{name} 缺少 <{key}>"))?;
            Ok(json!(v.1))
        })
    }

    fn expand(&self, name: &str, mut resolve: impl FnMut(&str) -> Result<Value>) -> Result<String> {
        let pattern = self
            .text
            .get(name)
            .with_context(|| format!("未找到模板 {name}"))?;
        let mut lines = Vec::new();
        for line in pattern.lines() {
            let is_json = json_row(line);
            let mut out = String::new();
            let mut at = 0;
            let (mut omitted, mut supplied) = (false, false);
            for caps in TOKEN.captures_iter(line) {
                let token = caps.get(0).unwrap();
                let value = resolve(&caps[1])?;
                out.push_str(&line[at..token.start()]);
                if !is_json && (value.is_null() || value.as_array().is_some_and(Vec::is_empty)) {
                    omitted = true;
                    at = token.end();
                    continue;
                }
                supplied = true;
                match value {
                    Value::String(s) if !is_json => out.push_str(&s),
                    value => out.push_str(&value.to_string()),
                }
                at = token.end();
            }
            if is_json || !omitted || supplied {
                out.push_str(&line[at..]);
                if is_json && self.omit_empty_json {
                    let mut row = serde_json::from_str::<Value>(&out)?;
                    if !prune(&mut row) {
                        continue;
                    }
                    out = row.to_string();
                }
                if !out.is_empty() || line.is_empty() {
                    lines.push(out)
                }
            }
        }
        let output = lines.join("\n");
        if structured(name) {
            return Ok(output.trim_matches('\n').to_owned());
        }
        Ok(output)
    }

    pub fn base(&self, cfg: &Config, source: &Source) -> Result<String> {
        let route = crate::routing::resolve(cfg, &source.id, "", false)?;
        let source = if route.source_id == source.id {
            source
        } else if let Some(owner) = cfg.source(&route.source_id) {
            owner
        } else {
            return Ok(String::new());
        };
        let pattern = source.base_pattern()?;
        if !pattern.contains(BASE_REF) {
            return Ok(pattern.into());
        }
        let kind = source.kind();
        let owner = source.label.strip_suffix(" iLink").unwrap_or(&source.label);
        let info = if kind == SourceKind::Briefing {
            String::new()
        } else {
            let channel = cfg.channel(source);
            let name = if kind.is_group() {
                "group_info"
            } else {
                "private_info"
            };
            self.expand(name, |key| {
                Ok(match key {
                    "session.owner" => json!(owner),
                    "source.id" => json!(source.id),
                    "source.name" => json!(source.label),
                    "channel.type" => json!(channel.r#type),
                    "channel.id" if channel.id.is_empty() => Value::Null,
                    "channel.id" => json!(channel.id),
                    "channel.name" => json!(channel.name),
                    _ => bail!("未知会话信息字段 {key}"),
                })
            })?
        };
        let effective = source.effective_role(cfg)?;
        let protocol = self.render("protocol", &[("bridge.actions", ACTIONS)])?;
        let base = self.render(
            "base_instructions",
            &[
                ("bridge.protocol", &protocol),
                ("session.info", &info),
                ("role.effective", effective),
            ],
        )?;
        // Trim only after composition so the default spacing survives an empty role.
        Ok(pattern
            .replace(BASE_REF, &base)
            .trim_matches('\n')
            .to_owned())
    }

    pub fn render_batch(&self, batch: &Batch, is_group: bool) -> Result<AgentRequest> {
        let name = match (is_group, batch.request.is_some()) {
            (false, true) => "private_request",
            (true, true) => "group_request",
            (true, false) => "idle_request",
            (false, false) => bail!("私聊输入缺少请求"),
        };
        let mut images = vec![];
        let mut prompt = self.expand(name, |key| match key {
            "session.pending_materials" => self.list("material", &batch.materials, &mut images),
            "session.pending_group_messages" => {
                self.list("group_message", &batch.group_messages, &mut images)
            }
            _ => self.value(
                batch.request.as_ref().context("静默巡检没有发言人")?,
                key,
                &mut images,
            ),
        })?;
        if let Some(request) = &batch.request {
            if let Some(id) = request
                .quote
                .as_ref()
                .and_then(|q| q.source_session_id.as_deref())
            {
                let hint = self.render("cc_source", &[("quote.source_session_id", id)])?;
                if !hint.is_empty() {
                    prompt.push('\n');
                    prompt.push_str(&hint)
                }
            }
            if is_group {
                let suffix = self.render("group_explicit", &[])?;
                if !suffix.is_empty() {
                    prompt.push('\n');
                    prompt.push_str(&suffix)
                }
            }
        }
        Ok(AgentRequest { prompt, images })
    }

    fn list(&self, name: &str, messages: &[Message], images: &mut Vec<String>) -> Result<Value> {
        let objects = json_row(&self.text[name]);
        let mut rows = Vec::with_capacity(messages.len());
        for msg in messages {
            let row = self.expand(name, |key| self.value(msg, key, images))?;
            if row.is_empty() && self.omit_empty_json {
                continue;
            }
            // Preserve raw messages that happen to look like JSON as data.
            rows.push(if objects {
                serde_json::from_str(&row).context("消息行格式错误")?
            } else {
                Value::String(row)
            });
        }
        Ok(Value::Array(rows))
    }

    fn sender(&self, sender: &Sender) -> Result<String> {
        self.render(
            if sender.name.is_empty() {
                "sender_unknown"
            } else {
                "sender_known"
            },
            &[("sender.name", &sender.name), ("sender.id", &sender.id)],
        )
    }

    fn value(&self, msg: &Message, key: &str, images: &mut Vec<String>) -> Result<Value> {
        Ok(match key.split_once('.').map(|(_, k)| k) {
            Some("sender") => json!(self.sender(&msg.sender)?),
            Some("time") => {
                if msg.time == 0 {
                    Value::Null
                } else {
                    let dt = DateTime::from_timestamp(i64::try_from(msg.time)?, 0)
                        .context("消息时间无效")?;
                    json!(
                        dt.with_timezone(&FixedOffset::east_opt(8 * 3600).unwrap())
                            .format("%Y-%m-%d %H:%M:%S")
                            .to_string()
                    )
                }
            }
            Some("source_id") => json!(msg.source_id),
            Some("content") => {
                let parts = msg
                    .items
                    .iter()
                    .map(|item| self.item(item, images))
                    .collect::<Result<Vec<_>>>()?;
                json!(parts.join("\n"))
            }
            Some("quote") => match &msg.quote {
                None => Value::Null,
                Some(q) if q.content.is_empty() => json!(self.render("quote_missing", &[])?),
                Some(q) => json!(self.render("quote", &[("quote.content", &q.content)])?),
            },
            _ => bail!("未知消息字段 {key}"),
        })
    }

    fn item(&self, item: &MessageItem, images: &mut Vec<String>) -> Result<String> {
        match item {
            MessageItem::Text { text } => self.render("text", &[("item.text", text)]),
            MessageItem::Voice { transcript } => {
                self.render("voice", &[("voice.transcript", transcript)])
            }
            MessageItem::File { display_name, path } => {
                let local = path.rsplit(['/', '\\']).next().unwrap_or(path);
                self.render(
                    "file",
                    &[
                        (
                            "file.display_name",
                            if display_name.is_empty() {
                                local
                            } else {
                                display_name
                            },
                        ),
                        ("file.path", path),
                        ("file.name", local),
                    ],
                )
            }
            MessageItem::Image { path, quality } => {
                images.push(path.clone());
                self.render(
                    "image",
                    &[
                        ("image.index", &images.len().to_string()),
                        ("image.quality", quality),
                        ("image.path", path),
                    ],
                )
            }
            MessageItem::Unavailable { kind, reason } => self.render(
                "media_unavailable",
                &[("item.type", kind), ("item.reason", reason)],
            ),
            MessageItem::WechatFile {
                display_name,
                pending,
            } => self.render(
                if *pending {
                    "wechat_file_pending"
                } else {
                    "wechat_file_missing"
                },
                &[("file.display_name", display_name)],
            ),
            MessageItem::Location { fields } => self.render(
                "wechat_location",
                &[("location.fields", &self.wechat_fields(fields)?)],
            ),
            MessageItem::Card {
                title,
                subtype,
                fields,
            } => {
                let details = if fields.is_empty() {
                    "[卡片未提供说明、内容或链接]".into()
                } else {
                    self.wechat_fields(fields)?
                };
                self.render(
                    "wechat_card",
                    &[
                        ("card.title", title),
                        ("card.type", subtype),
                        ("card.fields", &details),
                    ],
                )
            }
            MessageItem::ForwardRecord { title, lines } => self.forward_record(title, lines),
            MessageItem::Forwarded { content } => Ok(content.clone()),
        }
    }

    fn wechat_fields(&self, fields: &[(String, String)]) -> Result<String> {
        let mut rows = Vec::new();
        for (label, value) in fields {
            rows.push(self.render(
                "wechat_field",
                &[("field.label", label), ("field.value", value)],
            )?);
        }
        Ok(rows.join("\n"))
    }

    fn forward_record(&self, title: &str, lines: &[crate::message::ForwardLine]) -> Result<String> {
        use crate::message::ForwardContent;
        let mut rows = vec![self.render("forward_header", &[("record.title", title)])?];
        for line in lines {
            let content = match &line.content {
                ForwardContent::Text(text) => text.clone(),
                ForwardContent::Attachment { kind, display_name } => self.render(
                    "forward_item",
                    &[("file.type", kind), ("file.display_name", display_name)],
                )?,
            };
            let time = if line.time.is_empty() {
                String::new()
            } else {
                format!(" {}", line.time)
            };
            rows.push(self.render(
                "forward_line",
                &[
                    ("forward.sender", &line.sender),
                    ("forward.time", &time),
                    ("forward.content", &content),
                ],
            )?);
        }
        // Without an exported forward.txt keep the full record in the prompt.
        let record = self.render(
            "forward_summary",
            &[
                ("record.excerpt", &rows.join("\n")),
                ("record.hint", ""),
                ("record.notes", ""),
            ],
        )?;
        Ok(record.trim_matches('\n').to_owned())
    }
}

fn structured(name: &str) -> bool {
    matches!(
        name,
        "private_request"
            | "group_request"
            | "idle_request"
            | "material"
            | "group_message"
            | "private_info"
            | "group_info"
    )
}
fn json_row(line: &str) -> bool {
    let line = line.trim_start();
    line.starts_with('{') && (TOKEN.is_match(line) || line == "{}")
}

// Prune from the leaves up. Do not reinterpret strings like "[]" as data.
fn prune(value: &mut Value) -> bool {
    match value {
        Value::Null => false,
        Value::String(s) => !s.is_empty(),
        Value::Object(map) => {
            map.retain(|_, v| prune(v));
            !map.is_empty()
        }
        Value::Array(rows) => {
            rows.retain_mut(prune);
            !rows.is_empty()
        }
        _ => true,
    }
}
