//! Decode inbound events without making network or SDK calls. Routing and
//! prompt rendering happen after this boundary.
use crate::message::{ForwardContent, ForwardLine, Message, MessageItem as Item, Quote, Sender};
use anyhow::{Context, Result, ensure};
use roxmltree::{Document, Node};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fmt::Write;

/// Local media, indexed by its position in the wire message (including text).
pub type Media = BTreeMap<usize, Item>;

fn media_at(media: &Media, index: usize, kind: &str) -> Item {
    media
        .get(&index)
        .cloned()
        .unwrap_or_else(|| Item::Unavailable {
            kind: kind.into(),
            reason: "未读取".into(),
        })
}

fn string(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

// iLink transmits some uint64 identifiers as strings, others as numbers.
fn identifier(value: &Value) -> String {
    match value {
        Value::String(s) => s.clone(),
        Value::Number(n) if n.is_u64() => n.to_string(),
        _ => String::new(),
    }
}

// Match Python's json.dumps(parts), including spaces and ASCII escapes.
fn legacy_id(parts: &[&str]) -> String {
    let elements: Vec<_> = parts.iter().map(|s| Value::from(*s).to_string()).collect();
    let mut serialized = String::new();
    for unit in format!("[{}]", elements.join(", ")).encode_utf16() {
        if unit < 0x7f {
            serialized.push(unit as u8 as char);
        } else {
            write!(serialized, "\\u{unit:04x}").unwrap();
        }
    }
    format!("{:x}", Sha256::digest(serialized))
}

pub fn ilink_reference_key(account: &str, bot_id: &str, peer: &str, id: &str) -> Option<String> {
    (!id.is_empty()
        && id.len() <= 20
        && !id.starts_with('0')
        && id.bytes().all(|b| b.is_ascii_digit()))
    .then(|| legacy_id(&[account, bot_id, peer, id]))
}

fn ilink_quote(reference: &Value, cached: &Value, message_id: String) -> Quote {
    let inline = string(&reference["message_item"]["text_item"]["text"]);
    let saved = string(&cached["text"]);
    let content = [inline, saved, string(&reference["title"])]
        .into_iter()
        .find(|text| !text.trim().is_empty())
        .unwrap_or_default();
    // Never accept an origin supplied by the incoming caption or payload.
    let source_session_id = cached["cc_session_id"]
        .as_str()
        .filter(|id| {
            !id.is_empty() && cached["sent"] == true && !content.is_empty() && content == saved
        })
        .map(str::to_owned);
    Quote {
        message_id,
        content: content.into(),
        source_session_id,
    }
}

pub fn ilink(
    account: &str,
    bot_id: &str,
    raw: &Value,
    references: &Value,
    media: &Media,
) -> Result<Message> {
    ensure!(
        raw.get("message_type").is_none_or(|t| *t == 1),
        "iLink 非用户来信"
    );
    let peer = string(&raw["from_user_id"]);
    let mut id = identifier(&raw["message_id"]);
    if id.is_empty() || id == "0" {
        id = identifier(&raw["client_id"]);
    }
    ensure!(
        !peer.is_empty() && !id.is_empty(),
        "iLink 缺少发件人或消息 ID"
    );
    let mut msg = Message {
        id,
        source_id: format!("ilink:{account}:{peer}"),
        sender: Sender {
            id: peer.into(),
            ..Default::default()
        },
        time: raw["create_time_ms"].as_u64().unwrap_or_default() / 1000,
        ..Default::default()
    };
    let items = raw["item_list"]
        .as_array()
        .context("iLink 缺少 item_list")?;
    for (index, item) in items.iter().enumerate() {
        let content = match item["type"].as_u64() {
            Some(1) => Item::Text {
                text: string(&item["text_item"]["text"]).into(),
            },
            Some(2) => media_at(media, index, "图片"),
            Some(3) if item["voice_item"]["text"].is_string() => Item::Voice {
                transcript: string(&item["voice_item"]["text"]).into(),
            },
            Some(3) => media_at(media, index, "语音"),
            Some(4) => media_at(media, index, "文件"),
            _ => media_at(media, index, "iLink 附件"),
        };
        msg.items.push(content);
        let reference = &item["ref_msg"];
        if reference.as_object().is_none_or(|r| r.is_empty()) {
            continue;
        }
        let id = identifier(&reference["svr_id"]);
        let cached = ilink_reference_key(account, bot_id, peer, &id)
            .and_then(|key| references.get(key))
            .unwrap_or(&Value::Null);
        let quote = ilink_quote(reference, cached, id);
        if let Some(existing) = &mut msg.quote {
            // Multiple items can carry references. Retain their text as
            // background, but never infer a single origin for the group.
            existing.content.push('\n');
            existing.content.push_str(&quote.content);
            existing.message_id.clear();
            existing.source_session_id = None;
        } else {
            msg.quote = Some(quote);
        }
    }
    Ok(msg)
}

// As in Bridge 1.x, only strip the first standalone @name. An address
// such as user@example.com does not trigger a group request.
fn remove_mention(text: &mut String) -> bool {
    for (pos, _) in text.match_indices('@') {
        if pos > 0 && !text[..pos].ends_with(char::is_whitespace) {
            continue;
        }
        let rest = &text[pos..];
        let length = rest.find(char::is_whitespace).unwrap_or(rest.len());
        if length > 1 {
            let end = text.len() - rest[length..].trim_start().len();
            text.replace_range(pos..end, "");
            return true;
        }
    }
    false
}

pub fn wecom(frame: &Value, media: &Media) -> Result<Option<Message>> {
    let body = &frame["body"];
    let sender = string(&body["from"]["userid"]);
    let id = string(&body["msgid"]);
    if sender.trim().is_empty() || id.trim().is_empty() {
        return Ok(None);
    }
    let kind = string(&body["msgtype"]);
    let chat = string(&body["chatid"]);
    let group = body["chattype"] == "group";
    let source_id = match string(&body["chattype"]) {
        "single" if matches!(kind, "text" | "voice" | "image" | "file" | "mixed") => {
            format!("wecom:{sender}")
        }
        "group" if !chat.is_empty() && matches!(kind, "text" | "mixed") => {
            format!("wecom:group:{chat}")
        }
        _ => return Ok(None),
    };
    let parts = if kind == "mixed" {
        body["mixed"]["msg_item"]
            .as_array()
            .context("企微混合消息缺少 msg_item")?
            .as_slice()
    } else {
        std::slice::from_ref(body)
    };
    let mut mentioned = false;
    let mut items = Vec::new();
    for (index, part) in parts.iter().enumerate() {
        let item = match string(&part["msgtype"]) {
            "text" => {
                let mut text = string(&part["text"]["content"]).trim().to_owned();
                if group && !mentioned {
                    mentioned = remove_mention(&mut text);
                }
                if text.trim().is_empty() {
                    continue;
                }
                Item::Text { text }
            }
            "voice" => Item::Voice {
                transcript: string(&part["voice"]["content"]).trim().into(),
            },
            "image" => media_at(media, index, "图片"),
            "file" => media_at(media, index, "文件"),
            _ => media_at(media, index, "企微附件"),
        };
        items.push(item);
    }
    if items.is_empty() || (group && !mentioned) {
        return Ok(None);
    }
    let quote = &body["quote"];
    let quoted = string(&quote["text"]["content"]);
    Ok(Some(Message {
        id: id.into(),
        source_id,
        sender: Sender {
            id: sender.into(),
            ..Default::default()
        },
        time: body["create_time"].as_u64().unwrap_or_default(),
        items,
        quote: (!quoted.is_empty()).then(|| Quote {
            message_id: identifier(&quote["msgid"]),
            content: quoted.into(),
            source_session_id: None,
        }),
    }))
}

fn child_text<'a>(node: Node<'a, '_>, tag: &str) -> Option<&'a str> {
    node.children()
        .find(|n| n.has_tag_name(tag))
        .and_then(|n| n.text())
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

fn wechat_record(title: &str, record: &str) -> Item {
    // The card's description is only a preview. Read the actual records,
    // including inline nested recordinfo entries, in document order.
    let mut lines = vec![];
    if let Ok(doc) = Document::parse(record) {
        for item in doc.descendants().filter(|node| {
            node.has_tag_name("dataitem")
                && node.parent().is_some_and(|p| p.has_tag_name("datalist"))
        }) {
            let title = child_text(item, "datatitle");
            let sender = child_text(item, "sourcename").or_else(|| {
                item.children()
                    .find(|n| n.has_tag_name("dataitemsource"))
                    .and_then(|source| child_text(source, "realchatname"))
            });
            let content = match item.attribute("datatype").unwrap_or_default() {
                "1" => ForwardContent::Text(
                    child_text(item, "datadesc")
                        .or(title)
                        .unwrap_or("[空文字]")
                        .into(),
                ),
                "17" => ForwardContent::Text("[嵌套聊天记录]".into()),
                kind => ForwardContent::Attachment {
                    kind: match kind {
                        "2" => "图片",
                        "3" => "语音",
                        "4" => "视频",
                        "8" => "文件",
                        _ => "附件/卡片",
                    }
                    .into(),
                    display_name: title.unwrap_or_default().into(),
                },
            };
            lines.push(ForwardLine {
                sender: sender.unwrap_or("未知发送者").into(),
                time: child_text(item, "sourcetime").unwrap_or_default().into(),
                content,
            });
        }
    }
    if lines.is_empty() {
        return Item::Unavailable {
            kind: "合并转发".into(),
            reason: "缺少记录正文".into(),
        };
    }
    Item::ForwardRecord {
        title: title.into(),
        lines,
    }
}

fn wechat_metadata(kind: &str, content: &str, prepared: Option<&Item>) -> Item {
    let unavailable = |reason: &str| {
        prepared.cloned().unwrap_or_else(|| Item::Unavailable {
            kind: kind.into(),
            reason: reason.into(),
        })
    };
    let Ok(doc) = Document::parse(content) else {
        return unavailable("读取失败");
    };
    let root = doc.root_element();
    if kind == "位置" {
        let Some(location) = root.children().find(|n| n.has_tag_name("location")) else {
            return unavailable("缺少位置元数据");
        };
        let fields: Vec<_> = [
            ("名称", "poiname"),
            ("地址", "label"),
            ("纬度", "x"),
            ("经度", "y"),
        ]
        .into_iter()
        .filter_map(|(label, key)| Some((label.into(), location.attribute(key)?.trim().to_owned())))
        .filter(|(_, value)| !value.is_empty())
        .collect();
        return if fields.is_empty() {
            unavailable("缺少位置元数据")
        } else {
            Item::Location { fields }
        };
    }
    let Some(app) = root.children().find(|n| n.has_tag_name("appmsg")) else {
        return unavailable("缺少元数据");
    };
    let subtype = child_text(app, "type").unwrap_or("未知");
    let title = child_text(app, "title");
    if let Some(item) = prepared {
        if let (Item::File { path, .. }, Some(title)) = (item, title)
            && matches!(subtype, "6" | "74")
        {
            return Item::File {
                display_name: title.into(),
                path: path.clone(),
            };
        }
        return item.clone();
    }
    if subtype == "19" {
        return wechat_record(
            title.unwrap_or("聊天记录"),
            child_text(app, "recorditem").unwrap_or_default(),
        );
    }
    let title = title.unwrap_or("未命名").into();
    if matches!(subtype, "6" | "74") {
        return Item::WechatFile {
            display_name: title,
            pending: subtype == "74",
        };
    }
    let fields = [("说明", "des"), ("内容", "content"), ("链接", "url")]
        .into_iter()
        .filter_map(|(label, key)| Some((label.into(), child_text(app, key)?.into())))
        .collect();
    Item::Card {
        title,
        subtype: subtype.into(),
        fields,
    }
}

/// Listener event. The router applies bindings and group prefixes. Parse
/// metadata here, keeping raw XML and transfer credentials out of the model.
pub fn wechat(raw: &Value, self_id: &str, media: &Media) -> Result<Option<Message>> {
    let source = string(&raw["username"]);
    let sender = string(&raw["sender_username"]);
    if source.is_empty() || sender.is_empty() || sender == self_id || raw["is_self"] == true {
        return Ok(None);
    }
    let kind = string(&raw["type"]);
    let content = string(&raw["content"]);
    let content = content
        .strip_prefix(&format!("{sender}:\n"))
        .unwrap_or(content);
    let item = match kind {
        "文本" => Item::Text {
            text: content.into(),
        },
        "文件" | "文件/链接/卡片" | "位置" => {
            wechat_metadata(kind, content, media.get(&0))
        }
        "图片" | "视频" | "语音" => media_at(media, 0, kind),
        _ => return Ok(None),
    };
    let local = identifier(&raw["local_id"]);
    let order = identifier(&raw["sort_seq"]);
    ensure!(
        !local.is_empty() && !order.is_empty(),
        "微信消息缺少本地 ID 或序号"
    );
    let shard = identifier(&raw["shard"]);
    Ok(Some(Message {
        id: legacy_id(&[self_id, source, &shard, &local, &order]),
        source_id: source.into(),
        sender: Sender {
            id: sender.into(),
            ..Default::default()
        },
        time: raw["create_time"].as_u64().unwrap_or_default(),
        items: vec![item],
        quote: None,
    }))
}
