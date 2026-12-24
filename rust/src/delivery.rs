//! Build delivery plans from final model output. No filesystem or network I/O.
use crate::config::{Config, SourceKind};
use crate::templates::Templates;
use regex::Regex;
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    Reply,
    File,
    Image,
    Copy,
    Briefing,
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

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub struct Plan {
    pub deliveries: Vec<Delivery>,
    pub errors: Vec<String>,
}

// Keep offsets into the original UTF-8 string. Code examples must never
// trigger a send, even when they span lines or contain literal [[/CC]].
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

const CITATION: &str = r#":codex-file-citation\{((?:[^"{}]|"(?:\\.|[^"\\])*")*)\}"#;

fn citation_fields(fields: &str) -> BTreeMap<&str, &str> {
    static FIELD: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r#"(\w+)="((?:\\.|[^"\\])*)""#).unwrap());
    FIELD
        .captures_iter(fields)
        .map(|field| {
            let (_, [key, value]) = field.extract();
            (key, value)
        })
        .collect()
}

/// Render references for text-only chat before computing the byte limit.
pub fn channel_text(text: &str, templates: &Templates) -> anyhow::Result<String> {
    static MARKER: LazyLock<Regex> = LazyLock::new(|| Regex::new(CITATION).unwrap());
    if !text.contains(":codex-file-citation{") {
        return Ok(text.into());
    }
    let visible = outside_code(text);
    let mut output = String::new();
    let mut pos = 0;
    for marker in MARKER.captures_iter(&visible) {
        let (whole, [raw]) = marker.extract();
        let start = marker.get(0).unwrap().start();
        output.push_str(&text[pos..start]);
        pos = start + whole.len();
        let fields = citation_fields(raw);
        let get = |key: &str| fields.get(key).copied().unwrap_or_default();
        let name = get("path")
            .trim_end_matches(['/', '\\'])
            .rsplit(['/', '\\'])
            .next()
            .unwrap_or_default();
        if !name.is_empty() {
            let reference = [name, get("sheet"), get("range")]
                .into_iter()
                .filter(|s| !s.is_empty())
                .collect::<Vec<_>>()
                .join(" · ");
            output.push_str(&templates.render("file_citation", &[("file.reference", &reference)])?);
        }
    }
    output.push_str(&text[pos..]);
    Ok(output)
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
            r"\[\[CC:(?:([^\]\r\n]*)\]\])?|\[\[/CC\]\]|\[\[FILE:([^\r\n]*?)\]\]",
            CITATION,
            r#"!\[(?:\\.|[^\]\r\n])*\]\(\s*(<[^>\r\n]+>|(?:[^()\r\n]|\([^()\r\n]*\))*?)\s*(?:\s+"[^"\r\n]*")?\)"#
        ].join("|")).unwrap()
    });
    let visible = outside_code(output);
    let mut reply = Reply::default();
    let mut pos = 0;
    let mut name = "";
    let mut depth = 0;
    let mut start = 0;
    for captures in ACTIONS.captures_iter(&visible) {
        let marker = captures.get(0).unwrap();
        if depth == 0 {
            reply.body.push_str(&output[pos..marker.start()]);
        }
        if !marker.as_str().starts_with("[[CC:") && marker.as_str() != "[[/CC]]" {
            if depth == 0 {
                let path = captures
                    .get(2)
                    .map(|m| m.as_str().trim().to_owned())
                    .or_else(|| {
                        let fields = citation_fields(captures.get(3)?.as_str());
                        fields
                            .get("path")
                            .filter(|_| fields.get("purpose") == Some(&"output"))
                            .map(|s| s.to_string())
                    })
                    .or_else(|| markdown_image(captures.get(4)?.as_str()));
                if let Some(path) = path {
                    if !path.is_empty() && !reply.files.contains(&path) {
                        reply.files.push(path);
                    }
                } else {
                    reply.body.push_str(&output[marker.range()]);
                }
            }
        } else if marker.as_str() == "[[/CC]]" {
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
    if reply.body == "[[NO_REPLY]]" {
        reply.body.clear();
    }
    reply
}

fn copy_target<'a>(config: &'a Config, name: &str) -> Result<&'a str, String> {
    let targets: BTreeSet<_> = config
        .sources
        .iter()
        .filter_map(|source| match source.kind() {
            SourceKind::ILink if source.label.strip_suffix(" iLink") == Some(name) => {
                Some(source.id.as_str())
            }
            SourceKind::Personal if source.label == name => {
                config.person_ilink(source).map(|link| link.id.as_str())
            }
            _ => None,
        })
        .collect();
    // Resolve identity before filtering. Muting one namesake cannot identify the other.
    let mut matches = config
        .sources
        .iter()
        .filter(|s| targets.contains(s.id.as_str()));
    let mut people = matches.clone();
    let missing = || format!("{name} 未找到唯一对应的 iLink 联系人");
    let first = people.next().ok_or_else(missing)?;
    if people.any(|s| first.person_id.is_empty() || s.person_id != first.person_id) {
        return Err(missing());
    }
    matches
        .find(|s| s.allows_notifications())
        .map(|s| s.id.as_str())
        .ok_or_else(|| format!("{name} 已关闭通知和抄送"))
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
        if reply_to.starts_with("ilink:") {
            plan.deliveries.push(main(file_kind(&file), file));
        } else {
            plan.errors.push("当前出口不支持文件发送".into());
        }
    }
    for (recipient, content) in reply.copies {
        match copy_target(config, &recipient) {
            Ok(target) => plan.deliveries.push(Delivery {
                kind: Kind::Copy,
                target: target.into(),
                recipient,
                content,
                source_session_id: Some(source_session_id.into()),
            }),
            Err(error) => plan.errors.push(error),
        }
    }
    plan
}

/// The recipient list is a configuration choice, never a model instruction.
pub fn briefing(config: &Config, source_session_id: &str, output: &str) -> Plan {
    let reply = parse(output);
    let mut plan = Plan {
        errors: reply.errors,
        ..Default::default()
    };
    if reply.body.is_empty() {
        plan.errors.push("每日简报正文为空".into());
        return plan;
    }
    for target in &config.daily_briefing.recipients {
        let Some(source) = config.source(target) else {
            plan.errors.push(format!("简报出口未登记 {target}"));
            continue;
        };
        let name = source.label.strip_suffix(" iLink").unwrap_or(&source.label);
        if !source.allows_notifications() {
            plan.errors.push(format!("{name} 已关闭通知和抄送"));
            continue;
        }
        plan.deliveries.push(Delivery {
            kind: Kind::Briefing,
            target: target.clone(),
            content: reply.body.clone(),
            recipient: name.into(),
            source_session_id: Some(source_session_id.into()),
        });
    }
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
