//! Assemble model instructions, request prompts, and live UI previews from domain
//! objects using the pure `templates` engine.
use crate::{
    agents::AgentRequest,
    config::Config,
    delivery,
    message::{ForwardContent, ForwardLine, Message, MessageItem, Quote, Sender},
    model::{SessionConfig, SessionKind},
    session::Batch,
    templates::{FieldValue, OutboundPart, Templates, expand_known_tokens},
};
use anyhow::{Context, Result, bail};
use chrono::{DateTime, FixedOffset};
use serde_json::{Value, json};

fn compose_base(
    cfg: &Config,
    session: &SessionConfig,
    kind: SessionKind,
    info: &str,
    templates: &Templates,
) -> Result<String> {
    let pattern = session.effective_pattern(kind);
    let protocol = if pattern.contains("<bridge.protocol>") {
        templates.render("protocol", &[("bridge.actions", delivery::ACTIONS)])?
    } else {
        String::new()
    };
    let expanded = expand_known_tokens(pattern, |key| match key {
        "bridge.protocol" => Some(protocol.as_str()),
        "session.info" => Some(info),
        "role.private" => Some(cfg.roles.private.trim()),
        "role.group" => Some(cfg.roles.group.trim()),
        "role.general" => Some(cfg.roles.general.trim()),
        _ => None,
    });
    // Trim outer blank lines if an edge token expanded to empty, but keep explicit trailing newline
    // when the user wrote a pure custom replacement without any tokens.
    if pattern.contains("<bridge.protocol>")
        || pattern.contains("<session.info>")
        || pattern.contains("<role.private>")
        || pattern.contains("<role.group>")
        || pattern.contains("<role.general>")
    {
        Ok(expanded.trim_matches('\n').to_owned())
    } else {
        Ok(expanded)
    }
}

/// Expand only the user-visible role references for `/prompt` (hiding internal protocol & session JSON).
pub fn expand_visible_prompt(cfg: &Config, session: &SessionConfig, kind: SessionKind) -> String {
    let pattern = session.effective_pattern(kind);
    expand_known_tokens(pattern, |key| match key {
        "bridge.protocol" | "session.info" => Some(""),
        "role.private" => Some(cfg.roles.private.trim()),
        "role.group" => Some(cfg.roles.group.trim()),
        "role.general" => Some(cfg.roles.general.trim()),
        _ => None,
    })
    .trim_matches('\n')
    .to_owned()
}

/// Build Codex/OpenCode `baseInstructions` for a real or virtual channel.
pub fn build_base_instructions(
    cfg: &Config,
    channel_id: &str,
    templates: &Templates,
) -> Result<String> {
    if let Some(vc) = cfg.virtual_channel(channel_id) {
        let recipient = cfg.virtual_cc_recipient_name(vc);
        let info = templates.render_with("virtual_info", |key| {
            Ok(match key {
                "contact.name" => json!(vc.name),
                "channel.id" => json!(vc.id),
                "recipient" => json!(recipient),
                _ => bail!("未知虚拟会话信息字段 {key}"),
            })
        })?;
        return compose_base(cfg, &vc.session, SessionKind::Virtual, &info, templates);
    }
    let route = cfg.route(channel_id, "", false)?;
    if route.session_id.is_empty() {
        return Ok(String::new());
    }
    let (contact, channel) = cfg
        .channel(&route.session_id)
        .context("找不到会话归属渠道")?;
    let kind = if contact.is_group() {
        SessionKind::Group
    } else {
        SessionKind::Private
    };
    let info_key = if contact.is_group() {
        "group_info"
    } else {
        "private_info"
    };
    let info = templates.render_with(info_key, |key| {
        Ok(match key {
            "contact.name" => json!(contact.name),
            "channel.id" => json!(channel.id),
            "channel.type" => json!(channel.platform.name()),
            "bot.name" => json!(channel.shared_bot_name(cfg)),
            _ => bail!("未知会话信息字段 {key}"),
        })
    })?;
    compose_base(cfg, &channel.session, kind, &info, templates)
}

/// Render a frozen `Batch` into the text prompt and ordered native image paths.
pub fn build_agent_request(
    batch: &Batch,
    is_group: bool,
    templates: &Templates,
) -> Result<AgentRequest> {
    let name = match (is_group, batch.request.is_some()) {
        (false, true) => "private_request",
        (true, true) => "group_request",
        (true, false) => "idle_request",
        (false, false) => bail!("私聊输入缺少请求"),
    };
    let mut images = vec![];
    let prompt = templates.render_with(name, |key| match key {
        "session.materials" => render_materials(&batch.materials, &mut images, templates),
        "session.messages" => {
            render_list("group_message", &batch.group_messages, &mut images, templates)
        }
        "quote.source" => {
            let Some(id) = batch
                .request
                .as_ref()
                .and_then(|r| r.quote.as_ref())
                .and_then(|q| q.source_session_id.as_deref())
            else {
                return Ok(Value::Null);
            };
            let hint = templates.render("cc_source", &[("quote.session_id", id)])?;
            Ok(if hint.is_empty() {
                Value::Null
            } else {
                json!(hint)
            })
        }
        "group.explicit" => {
            if !is_group || batch.request.is_none() {
                return Ok(Value::Null);
            }
            let suffix = templates.render("group_explicit", &[])?;
            Ok(if suffix.is_empty() {
                Value::Null
            } else {
                json!(suffix)
            })
        }
        _ => message_value(
            batch.request.as_ref().context("静默巡检没有发言人")?,
            key,
            &mut images,
            templates,
        ),
    })?;
    Ok(AgentRequest { prompt, images })
}

/// Render a realistic sample output for any template key (used by WinUI live preview).
pub fn preview_sample(key: &str, templates: &Templates) -> Result<String> {
    let sample_msg = |sender_name: &str, text: &str| Message {
        id: "sample-1".into(),
        source_id: "ilink:demo:peer".into(),
        sender: Sender {
            id: "wxid_sample".into(),
            name: sender_name.into(),
        },
        time: 1_766_548_800, // 2025-12-24 12:00:00 +08:00
        items: vec![MessageItem::Text { text: text.into() }],
        quote: None,
    };
    match key {
        "private_request" => {
            let mut req = sample_msg("张三", "请核对这份报价单");
            req.quote = Some(Quote {
                message_id: "q-1".into(),
                content: "上周五发过的初版报价".into(),
                source_session_id: None,
            });
            let mut mat = sample_msg("张三", "");
            mat.items = vec![MessageItem::File {
                display_name: "报价单.pdf".into(),
                path: r"C:\Workspace\报价单.pdf".into(),
            }];
            let batch = Batch {
                request: Some(req),
                materials: vec![mat],
                ..Default::default()
            };
            Ok(build_agent_request(&batch, false, templates)?.prompt)
        }
        "group_request" => {
            let batch = Batch {
                request: Some(sample_msg("张三", "汇总一下今天的进度")),
                group_messages: vec![sample_msg("李四", "图纸已审核完成")],
                ..Default::default()
            };
            Ok(build_agent_request(&batch, true, templates)?.prompt)
        }
        "idle_request" => {
            let batch = Batch {
                group_messages: vec![sample_msg("李四", "合同已盖章，下午寄出")],
                ..Default::default()
            };
            Ok(build_agent_request(&batch, true, templates)?.prompt)
        }
        _ => {
            let parts = templates.render_outbound_with(key, |var| Ok(sample_field_value(var, templates)))?;
            if parts.len() <= 1 {
                Ok(match parts.into_iter().next() {
                    Some(OutboundPart::Text(t)) => t,
                    Some(OutboundPart::Attachment(path)) => format!("[附件：{path}]"),
                    None => String::new(),
                })
            } else {
                Ok(parts
                    .into_iter()
                    .enumerate()
                    .map(|(i, part)| match part {
                        OutboundPart::Text(t) => format!("【第 {} 条消息】\n{t}", i + 1),
                        OutboundPart::Attachment(path) => {
                            format!("【第 {} 条消息（附件）】\n{path}", i + 1)
                        }
                    })
                    .collect::<Vec<_>>()
                    .join("\n\n"))
            }
        }
    }
}

fn sample_field_value(var: &str, templates: &Templates) -> FieldValue {
    if var == "wechat_bot.qr" {
        return FieldValue::Attachment(Some("[二维码名片]".into()));
    }
    FieldValue::Value(sample_var_value(var, templates))
}

fn sample_var_value(var: &str, templates: &Templates) -> Value {
    match var {
        "content" => json!("已完成核对，报价无误。"),
        "reason" => json!("对方已关闭通知和抄送"),
        "recipient" => json!("李四"),
        "contact.name" => json!("张三"),
        "contact.icon" => json!("👤"),
        "channel.id" => json!("ilink:demo:peer"),
        "channel.type" => json!("iLink"),
        "channel.role" => json!("公司私聊"),
        "channel.bindings" => json!("张三"),
        "bot.name" => json!("DX助理小号"),
        "wechat_bot.name" => json!("DX助理小号"),
        "session.id" => json!("thread-demo-001"),
        "session.backend" => json!("Codex"),
        "session.info" => json!(r#"{"会话所属人":"张三","渠道":"iLink","消息入口":"ilink:demo:peer"}"#),
        "session.materials" => json!([{"类型":"文件","名称":"报价单.pdf","路径":r"C:\Workspace\报价单.pdf"}]),
        "session.messages" => json!([{"发言人":"李四","时间":"2025-12-24 12:00:00","消息":"图纸已审核完成"}]),
        "session.attachments" => json!("2"),
        "message.content" => json!("请核对这份报价单"),
        "message.sender" => json!("张三"),
        "message.time" => json!("2025-12-24 12:00:00"),
        "message.quote" => json!("上周五发过的初版报价"),
        "message.channel_id" => json!("ilink:demo:peer"),
        "quote.session_id" => json!("thread-origin-001"),
        "quote.source" => json!("[抄送源对话：thread-origin-001]"),
        "group.explicit" => json!(templates.body("group_explicit").unwrap_or_default()),
        "item.text" => json!("请核对这份报价单"),
        "item.type" => json!("图片"),
        "item.reason" => json!("未读取"),
        "file.display_name" => json!("报价单.pdf"),
        "file.name" => json!("0.pdf"),
        "file.path" => json!(r"C:\Workspace\0.pdf"),
        "image.index" => json!(1),
        "image.path" => json!(r"C:\Workspace\img1.png"),
        "image.quality" => json!("原图"),
        "run.id" => json!("1"),
        "role.private" => json!("处理当前员工的请求。"),
        "role.group" => json!("群聊普通消息只作背景，按明确请求处理。"),
        "role.general" => json!("你是通用办公助理。"),
        "bridge.protocol" => json!(templates.body("protocol").unwrap_or_default()),
        "bridge.actions" => json!(delivery::ACTIONS),
        _ => json!("示例"),
    }
}

fn render_materials(
    messages: &[Message],
    images: &mut Vec<String>,
    templates: &Templates,
) -> Result<Value> {
    let mut rows = Vec::with_capacity(messages.len());
    for msg in messages {
        let row = render_message_content(msg, images, templates)?;
        let empty = match &row {
            Value::Null => true,
            Value::String(s) => s.is_empty(),
            Value::Array(items) => items.is_empty(),
            _ => false,
        };
        if empty && templates.omit_empty_json() {
            continue;
        }
        rows.push(row);
    }
    Ok(Value::Array(rows))
}

fn render_list(
    name: &str,
    messages: &[Message],
    images: &mut Vec<String>,
    templates: &Templates,
) -> Result<Value> {
    let objects = templates.is_json_template(name);
    let mut rows = Vec::with_capacity(messages.len());
    for msg in messages {
        let row = templates.render_with(name, |key| message_value(msg, key, images, templates))?;
        if row.is_empty() && templates.omit_empty_json() {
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

fn render_sender(sender: &Sender) -> &str {
    if sender.name.is_empty() {
        &sender.id
    } else {
        &sender.name
    }
}

fn render_message_content(
    msg: &Message,
    images: &mut Vec<String>,
    templates: &Templates,
) -> Result<Value> {
    let parts = msg
        .items
        .iter()
        .map(|item| render_item(item, images, templates))
        .collect::<Result<Vec<_>>>()?;
    if parts.is_empty() {
        return Ok(Value::String(String::new()));
    }
    if parts.len() == 1 {
        return Ok(parts.into_iter().next().unwrap());
    }
    if parts.iter().all(Value::is_string) {
        let joined = parts
            .into_iter()
            .filter_map(|v| match v {
                Value::String(s) => Some(s),
                _ => None,
            })
            .collect::<Vec<_>>()
            .join("\n");
        return Ok(Value::String(joined));
    }
    Ok(Value::Array(parts))
}

fn message_value(
    msg: &Message,
    key: &str,
    images: &mut Vec<String>,
    templates: &Templates,
) -> Result<Value> {
    Ok(match key {
        "message.sender" => json!(render_sender(&msg.sender)),
        "message.time" => {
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
        "message.channel_id" => json!(msg.source_id),
        "message.content" => render_message_content(msg, images, templates)?,
        "message.quote" => match &msg.quote {
            None => Value::Null,
            Some(q) if q.content.is_empty() => json!(templates.render("quote_missing", &[])?),
            Some(q) => json!(&q.content),
        },
        _ => bail!("未知消息字段 {key}"),
    })
}

fn render_item_template(
    key: &str,
    templates: &Templates,
    resolve: impl FnMut(&str) -> Result<Value>,
) -> Result<Value> {
    let rendered = templates.render_with(key, resolve)?;
    if templates.is_json_template(key) && !rendered.is_empty() {
        return serde_json::from_str(&rendered).with_context(|| format!("模板 {key} JSON 格式错误"));
    }
    Ok(Value::String(rendered))
}

fn render_item(
    item: &MessageItem,
    images: &mut Vec<String>,
    templates: &Templates,
) -> Result<Value> {
    match item {
        MessageItem::Text { text } => Ok(Value::String(text.clone())),
        MessageItem::Voice { transcript } => render_item_template("voice", templates, |k| {
            Ok(match k {
                "item.text" => json!(transcript),
                _ => bail!("voice 不支持 <{k}>"),
            })
        }),
        MessageItem::File { display_name, path } => {
            let local = path.rsplit(['/', '\\']).next().unwrap_or(path);
            let shown = if display_name.is_empty() {
                local
            } else {
                display_name
            };
            render_item_template("file", templates, |k| {
                Ok(match k {
                    "file.display_name" => json!(shown),
                    "file.path" => json!(path),
                    "file.name" => json!(local),
                    _ => bail!("file 不支持 <{k}>"),
                })
            })
        }
        MessageItem::Image { path, quality } => {
            images.push(path.clone());
            let index = images.len();
            render_item_template("image", templates, |k| {
                Ok(match k {
                    "image.index" => json!(index),
                    "image.quality" => json!(quality),
                    "image.path" => json!(path),
                    _ => bail!("image 不支持 <{k}>"),
                })
            })
        }
        MessageItem::Unavailable { kind, reason } => {
            render_item_template("media_unavailable", templates, |k| {
                Ok(match k {
                    "item.type" => json!(kind),
                    "item.reason" => json!(reason),
                    _ => bail!("media_unavailable 不支持 <{k}>"),
                })
            })
        }
        MessageItem::WechatFile {
            display_name,
            pending,
        } => Ok(json!({
            "类型": "文件",
            "名称": display_name,
            "状态": if *pending { "等待微信下载" } else { "本地未下载或校验未通过" },
        })),
        MessageItem::Location { fields } => {
            let mut map = serde_json::Map::new();
            map.insert("类型".into(), json!("位置"));
            for (label, value) in fields {
                map.insert(label.clone(), json!(value));
            }
            Ok(Value::Object(map))
        }
        MessageItem::Card {
            title,
            subtype,
            fields,
        } => {
            let mut map = serde_json::Map::new();
            map.insert("类型".into(), json!("卡片"));
            map.insert("标题".into(), json!(title));
            map.insert("子类型".into(), json!(subtype));
            if fields.is_empty() {
                map.insert("说明".into(), json!("卡片未提供说明、内容或链接"));
            } else {
                for (label, value) in fields {
                    map.insert(label.clone(), json!(value));
                }
            }
            Ok(Value::Object(map))
        }
        MessageItem::ForwardRecord { title, lines } => Ok(Value::String(forward_record(title, lines))),
        MessageItem::Forwarded { content } => Ok(Value::String(content.clone())),
    }
}

fn forward_record(title: &str, lines: &[ForwardLine]) -> String {
    let mut rows = vec![format!("合并转发：{title}")];
    for line in lines {
        let content = match &line.content {
            ForwardContent::Text(text) => text.clone(),
            ForwardContent::Attachment { kind, display_name } => {
                format!("[{kind}：{display_name}；正文未读取]")
            }
        };
        let time = if line.time.is_empty() {
            String::new()
        } else {
            format!(" {}", line.time)
        };
        rows.push(format!("{}{time}：{content}", line.sender));
    }
    rows.join("\n")
}
