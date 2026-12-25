//! Build delivery plans from final model output. No filesystem or network I/O.
use crate::config::Config;
use crate::model::{Platform, VirtualChannel};
use regex::Regex;
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

pub const ACTIONS: &str =
    "<bridge:file path=\"文件的完整绝对路径\"/>\n<bridge:cc to=\"收件人姓名\">抄送内容</bridge:cc>";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    Reply,
    File,
    Image,
    Copy,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Delivery {
    pub kind: Kind,
    pub target: String,
    /// Text before channel framing, or the local attachment path.
    pub content: String,
    pub recipient: String,
    pub source_session_id: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct CopyFailure {
    pub recipient: String,
    pub reason: String,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub struct Plan {
    pub deliveries: Vec<Delivery>,
    pub errors: Vec<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub copy_failures: Vec<CopyFailure>,
}

// Keep offsets into the original UTF-8 string. Code examples must never
// trigger a send, even when they span lines or contain literal </bridge:cc>.
fn outside_code(text: &str) -> String {
    let mut masked = String::with_capacity(text.len());
    let mut fence: Option<(&str, usize)> = None;
    for line in text.split_inclusive('\n') {
        let body = line.trim_start_matches([' ', '\t', '>']);
        let marker = match body.as_bytes().first() {
            Some(b'`') => "`",
            Some(b'~') => "~",
            _ => "",
        };
        let n = if marker.is_empty() {
            0
        } else {
            body.len() - body.trim_start_matches(marker).len()
        };
        let code = if let Some((token, width)) = fence {
            if marker == token && n >= width && body[n..].trim().is_empty() {
                fence = None;
            }
            true
        } else if n >= 3 && (marker == "~" || !body[n..].contains('`')) {
            fence = Some((marker, n));
            true
        } else {
            line.starts_with("    ") || line.starts_with('\t')
        };
        if code {
            masked.push_str(&" ".repeat(line.len()));
        } else {
            masked.push_str(line);
        }
    }
    static TICKS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"`+").unwrap());
    let mut inline = None;
    let mut bytes = masked.as_bytes().to_vec();
    for ticks in TICKS.find_iter(&masked) {
        if masked[..ticks.start()].ends_with('\\') {
            continue;
        }
        match inline {
            None => inline = Some((ticks.start(), ticks.len())),
            Some((start, width)) if ticks.len() == width => {
                bytes[start..ticks.end()].fill(b' ');
                inline = None;
            }
            _ => {}
        }
    }
    String::from_utf8(bytes).unwrap()
}

#[derive(Default)]
struct Reply {
    body: String,
    files: Vec<String>,
    copies: Vec<(String, String)>,
    errors: Vec<String>,
}

/// A single Unicode scalar is always kept intact.
pub fn split_text(mut text: &str, max_bytes: usize) -> Vec<String> {
    let mut parts = Vec::new();
    while !text.is_empty() {
        let limit = max_bytes.max(text.chars().next().unwrap().len_utf8());
        let (part, rest) = text.split_at(text.floor_char_boundary(limit));
        parts.push(part.into());
        text = rest;
    }
    parts
}

fn markdown_image(url: &str) -> Option<String> {
    let path = url.trim().trim_start_matches('<').trim_end_matches('>');
    let local = matches!(path.as_bytes(), [drive, b':', b'/' | b'\\', ..] if drive.is_ascii_alphabetic())
        || (path.starts_with('/') && !path.starts_with("//"));
    if !local || file_kind(path) != Kind::Image {
        return None;
    }
    let mut bytes = path.bytes().peekable();
    let mut decoded = Vec::new();
    while let Some(b) = bytes.next() {
        if b == b'%' && bytes.peek().is_some_and(u8::is_ascii_hexdigit) {
            let hex = [bytes.next()?, bytes.next()?];
            decoded.push(u8::from_str_radix(std::str::from_utf8(&hex).ok()?, 16).ok()?);
        } else {
            decoded.push(b);
        }
    }
    String::from_utf8(decoded).ok()
}

fn parse(output: &str) -> Reply {
    static ACTIONS: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(&[
            r#"<bridge:cc(?:\s+to="([^"\r\n]*)")?\s*>|</bridge:cc\s*>|<bridge:file\s+path="([^"\r\n]*)"\s*/>"#,
            r#"!\[(?:\\.|[^\]\r\n])*\]\(\s*(<[^>\r\n]+>|(?:[^()\r\n]|\([^()\r\n]*\))*?)\s*(?:\s+"[^"\r\n]*")?\)"#,
        ].join("|")).unwrap()
    });
    static NO_REPLY: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^<bridge:no_reply\s*/>$").unwrap());
    let visible = outside_code(output);
    let mut reply = Reply::default();
    let mut pos = 0;
    let mut name = "";
    let mut depth = 0;
    let mut start = 0;
    for captures in ACTIONS.captures_iter(&visible) {
        let marker = captures.get(0).unwrap();
        let raw = marker.as_str();
        if depth == 0 {
            reply.body.push_str(&output[pos..marker.start()]);
        }
        if !raw.starts_with("<bridge:cc") && !raw.starts_with("</bridge:cc") {
            if depth == 0 {
                let path = captures
                    .get(2)
                    .map(|m| m.as_str().trim().to_owned())
                    .or_else(|| markdown_image(captures.get(3)?.as_str()));
                if let Some(path) = path {
                    if !path.is_empty() && !reply.files.contains(&path) {
                        reply.files.push(path);
                    }
                } else {
                    reply.body.push_str(&output[marker.range()]);
                }
            }
        } else if raw.starts_with("</bridge:cc") {
            if depth == 0 {
                reply.errors.push("抄送结束标记缺少开始标记".into());
            } else {
                depth -= 1;
                if depth == 0 && !name.is_empty() {
                    let body = output[start..marker.start()].trim();
                    if body.is_empty() {
                        reply.errors.push(format!("{name} 的抄送正文为空"));
                    } else {
                        reply.copies.push((name.into(), body.into()));
                    }
                }
            }
        } else {
            if depth > 0 {
                name = "";
                reply.errors.push("抄送标记不能嵌套".into());
            } else {
                start = marker.end();
                name = captures.get(1).map_or("", |m| m.as_str().trim());
                if name.is_empty() {
                    reply.errors.push("抄送开始标记不完整或收件人为空".into());
                }
            }
            depth += 1;
        }
        pos = marker.end();
    }
    if depth == 0 {
        reply.body.push_str(&output[pos..]);
    } else if !name.is_empty() {
        reply.errors.push(format!("{name} 的抄送标记未闭合"));
    }
    reply.body = reply.body.trim().into();
    if NO_REPLY.is_match(&reply.body) {
        reply.body.clear();
    }
    reply
}

fn copy_targets<'a>(config: &'a Config, name: &str) -> Result<Vec<&'a str>, &'static str> {
    let mut people = config
        .contacts
        .iter()
        .filter(|contact| !contact.is_group() && contact.name == name);
    let missing = "未找到唯一对应的联系人";
    let contact = people.next().ok_or(missing)?;
    if people.next().is_some() {
        return Err(missing);
    }
    let targets: Vec<_> = contact
        .notification_targets()
        .into_iter()
        .map(|ch| ch.id.as_str())
        .collect();
    if targets.is_empty() {
        return Err("已关闭通知和抄送");
    }
    Ok(targets)
}

pub(crate) fn file_kind(path: &str) -> Kind {
    match path
        .rsplit('.')
        .next()
        .unwrap_or_default()
        .to_ascii_lowercase()
        .as_str()
    {
        "png" | "jpg" | "jpeg" | "gif" | "webp" | "bmp" | "tif" | "tiff" => Kind::Image,
        _ => Kind::File,
    }
}

pub fn plan(config: &Config, reply_to: &str, source_session_id: &str, output: &str) -> Plan {
    let reply = parse(output);
    let mut plan = Plan {
        errors: reply.errors,
        ..Default::default()
    };
    let main = |kind, content| Delivery {
        kind,
        content,
        target: reply_to.into(),
        recipient: String::new(),
        source_session_id: None,
    };
    if !reply.body.is_empty() {
        plan.deliveries.push(main(Kind::Reply, reply.body));
    }
    for file in reply.files {
        let supports_file = config
            .channel(reply_to)
            .map_or_else(|| reply_to.starts_with("ilink:"), |(_, ch)| ch.platform == Platform::ILink);
        if supports_file {
            plan.deliveries.push(main(file_kind(&file), file));
        } else {
            plan.errors.push("当前出口不支持文件发送".into());
        }
    }
    for (recipient, content) in reply.copies {
        match copy_targets(config, &recipient) {
            Ok(targets) => {
                for target in targets {
                    plan.deliveries.push(Delivery {
                        kind: Kind::Copy,
                        target: target.into(),
                        recipient: recipient.clone(),
                        content: content.clone(),
                        source_session_id: Some(source_session_id.into()),
                    });
                }
            }
            Err(reason) => {
                plan.errors.push(format!("{recipient} {reason}"));
                plan.copy_failures.push(CopyFailure {
                    recipient,
                    reason: reason.into(),
                });
            }
        }
    }
    plan
}

/// Virtual channels have no inbound chat peer (`reply_to = ""`).
/// Meaningful output is delivered only via CC:
/// - Explicit `<bridge:cc to="姓名">...</bridge:cc>` blocks in model output always route to their recipients;
/// - Otherwise, if the model produced non-empty text (not `<bridge:no_reply/>`) and this virtual
///   channel has a single configured `cc_to` target, send it as a single CC to that target.
pub fn plan_virtual(
    config: &Config,
    virtual_channel: &VirtualChannel,
    source_session_id: &str,
    output: &str,
) -> Plan {
    let reply = parse(output);
    let mut plan = Plan {
        errors: reply.errors,
        ..Default::default()
    };
    if !reply.copies.is_empty() {
        for (recipient, content) in reply.copies {
            match copy_targets(config, &recipient) {
                Ok(targets) => {
                    for target in targets {
                        plan.deliveries.push(Delivery {
                            kind: Kind::Copy,
                            target: target.into(),
                            recipient: recipient.clone(),
                            content: content.clone(),
                            source_session_id: Some(source_session_id.into()),
                        });
                    }
                }
                Err(reason) => {
                    plan.errors.push(format!("{recipient} {reason}"));
                    plan.copy_failures.push(CopyFailure {
                        recipient,
                        reason: reason.into(),
                    });
                }
            }
        }
        return plan;
    }
    if reply.body.is_empty() || virtual_channel.cc_to.is_empty() {
        return plan;
    }
    let target = &virtual_channel.cc_to;
    let Some((contact, ch)) = config.channel(target) else {
        let reason = "抄送出口未登记";
        plan.errors.push(format!("{target} {reason}"));
        plan.copy_failures.push(CopyFailure {
            recipient: target.clone(),
            reason: reason.into(),
        });
        return plan;
    };
    if !ch.allows_notifications() {
        let reason = "已关闭通知和抄送";
        plan.errors.push(format!("{} {reason}", contact.name));
        plan.copy_failures.push(CopyFailure {
            recipient: contact.name.clone(),
            reason: reason.into(),
        });
        return plan;
    }
    plan.deliveries.push(Delivery {
        kind: Kind::Copy,
        target: target.clone(),
        content: reply.body,
        recipient: contact.name.clone(),
        source_session_id: Some(source_session_id.into()),
    });
    plan
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Status {
    Sent,
    Failed,
    Unknown,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Receipt {
    pub status: Status,
    pub http: u16,
    pub ret: Option<i64>,
    pub errcode: Option<i64>,
    /// Redacted channel diagnostics for the local log only.
    pub error: String,
}

fn safe_error(body: &Value, redact: &[&str]) -> String {
    static SECRETS: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
        r#"(?is)\{.*|(?:[\w.-]*[_-])?(?:token|secret|key|ticket|authorization|cookie|password|user_id|body|text|content|param)["']?\s*[:=：].*|https?://\S+|\bbearer\s+\S+|[\w.-]+@\S+|[a-z0-9_+/%=-]{24,}|\d{7,}"#
    ).unwrap()
    });
    let mut detail = ["errmsg", "err_msg", "message", "msg"]
        .iter()
        .find_map(|key| body[key].as_str().filter(|s| !s.is_empty()))
        .unwrap_or_default()
        .to_owned();
    let mut fields = redact.to_vec();
    fields.sort_unstable_by_key(|s| std::cmp::Reverse(s.len()));
    for field in fields.into_iter().filter(|s| !s.is_empty()) {
        detail = detail.replace(field, "[redacted]");
    }
    SECRETS
        .replace_all(&detail, "[redacted]")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(200)
        .collect()
}

pub fn ilink_receipt(http: u16, body: &Value, redact: &[&str]) -> Receipt {
    let code = |key: &str| {
        let raw = &body[key];
        raw.as_i64().or_else(|| raw.as_str()?.parse::<i64>().ok())
    };
    let ret = code("ret");
    let errcode = code("errcode");
    let valid = body.is_object()
        && (body.get("ret").is_none() || ret.is_some())
        && (body.get("errcode").is_none() || errcode.is_some());
    let status = if !(200..300).contains(&http) {
        Status::Unknown
    } else if ret.unwrap_or(0) != 0 || errcode.unwrap_or(0) != 0 {
        Status::Failed
    } else if valid {
        Status::Sent
    } else {
        Status::Unknown
    };
    Receipt {
        status,
        http,
        ret,
        errcode,
        error: if status == Status::Sent {
            String::new()
        } else {
            safe_error(body, redact)
        },
    }
}

/// One instance per reply. Identical images for different recipients are independent.
#[derive(Default)]
pub struct ImageDedup(BTreeMap<String, BTreeSet<[u8; 32]>>);

impl ImageDedup {
    pub fn pending(&self, target: &str, bytes: &[u8]) -> Option<[u8; 32]> {
        self.pending_digest(target, Sha256::digest(bytes).into())
    }

    pub(crate) fn pending_digest(&self, target: &str, hash: [u8; 32]) -> Option<[u8; 32]> {
        (!self.0.get(target).is_some_and(|sent| sent.contains(&hash))).then_some(hash)
    }

    pub fn record(&mut self, target: &str, hash: [u8; 32], status: Status) {
        if status == Status::Sent {
            self.0.entry(target.into()).or_default().insert(hash);
        }
    }
}
