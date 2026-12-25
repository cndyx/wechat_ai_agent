//! Pure template store, validator, and single-pass renderer.
//! Has zero dependencies on Bridge domain types (Config, Contact, Channel, Session, Message).
use super::catalog::{Catalog, MESSAGE_SPLIT, TemplateSpec, renamed_key_hint};
use anyhow::{Context, Result, bail, ensure};
use regex::Regex;
use serde_json::{Value, json};
use std::{collections::BTreeMap, sync::LazyLock};

pub const OMIT_EMPTY_JSON: &str = "omit_empty_json";
const SPLIT_TOKEN: &str = "<message.split>";

static TOKEN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"<([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*)>").unwrap());
static OUTBOUND_MARKER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"<([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*)>|<bridge:file\s+path="([^"\r\n]+)"\s*/>"#)
        .unwrap()
});
static BRIDGE_ACTION_TAG: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r#"<bridge:file\s+path="[^"\r\n]+"\s*/>|<bridge:cc\s+to="[^"\r\n]+"\s*>|</bridge:cc\s*>|<bridge:no_reply\s*/>"#,
    )
    .unwrap()
});

/// Single-pass expansion of known `<token>` spans without re-scanning substituted text.
/// Unknown tokens and non-token `<...>` text stay literal.
pub fn expand_known_tokens<'a>(
    pattern: &str,
    mut lookup: impl FnMut(&str) -> Option<&'a str>,
) -> String {
    let mut out = String::with_capacity(pattern.len());
    let mut at = 0;
    for caps in TOKEN.captures_iter(pattern) {
        let token = caps.get(0).unwrap();
        if let Some(value) = lookup(&caps[1]) {
            out.push_str(&pattern[at..token.start()]);
            out.push_str(value);
            at = token.end();
        }
    }
    out.push_str(&pattern[at..]);
    out
}

/// One rendered outbound piece from a `conversation` or `menu` template.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum OutboundPart {
    Text(String),
    Attachment(String),
}

/// Typed value returned by a domain resolver when rendering outbound templates.
#[derive(Clone, Debug)]
pub enum FieldValue {
    Value(Value),
    Attachment(Option<String>),
}

impl From<Value> for FieldValue {
    fn from(v: Value) -> Self {
        Self::Value(v)
    }
}

impl From<&str> for FieldValue {
    fn from(s: &str) -> Self {
        Self::Value(json!(s))
    }
}

impl From<String> for FieldValue {
    fn from(s: String) -> Self {
        Self::Value(json!(s))
    }
}

#[derive(Clone, Debug)]
pub struct Templates {
    text: BTreeMap<String, String>,
    omit_empty_json: bool,
}

impl Default for Templates {
    fn default() -> Self {
        Self::new(&BTreeMap::new()).expect("内置默认模板必须有效")
    }
}

impl Templates {
    pub fn new(overrides: &BTreeMap<String, String>) -> Result<Self> {
        let catalog = Catalog::global();
        let mut text: BTreeMap<String, String> = catalog
            .templates
            .iter()
            .map(|spec| (spec.key.clone(), spec.body.clone()))
            .collect();
        let mut omit_empty_json = true;
        for (name, body) in overrides {
            if name == OMIT_EMPTY_JSON {
                omit_empty_json = body.parse().context("omit_empty_json 应为 true 或 false")?;
                continue;
            }
            let spec = match catalog.get(name) {
                Some(spec) => spec,
                None => {
                    if let Some(new_name) = renamed_key_hint(name) {
                        bail!("模板 {name} 已更名为 {new_name}");
                    }
                    bail!("未知模板 {name}，请使用 2.0 模板");
                }
            };
            validate_body(spec, body)?;
            text.insert(name.clone(), body.clone());
        }
        let templates = Self {
            text,
            omit_empty_json,
        };
        // Preflight every overridden or JSON-bearing template using neutral sample values.
        for spec in &catalog.templates {
            if overrides.contains_key(&spec.key)
                || templates.text[&spec.key].lines().any(is_json_row)
            {
                if spec.supports_split() {
                    templates.render_outbound_with(&spec.key, |var| {
                        Ok(FieldValue::Value(probe_value(var)))
                    })?;
                } else {
                    templates.render_with(&spec.key, |var| Ok(probe_value(var)))?;
                }
            }
        }
        Ok(templates)
    }

    pub fn len(&self) -> usize {
        self.text.len()
    }

    pub fn is_empty(&self) -> bool {
        self.text.is_empty()
    }

    pub fn omit_empty_json(&self) -> bool {
        self.omit_empty_json
    }

    pub fn body(&self, key: &str) -> Option<&str> {
        self.text.get(key).map(String::as_str)
    }

    pub fn is_json_template(&self, name: &str) -> bool {
        self.text.get(name).is_some_and(|body| is_json_row(body))
    }

    /// Split a template body around `<message.split>` before variable substitution,
    /// so user/model content can never inject a split boundary.
    pub fn split_segments(&self, name: &str) -> Result<Vec<&str>> {
        let spec = Catalog::global()
            .get(name)
            .with_context(|| format!("未找到模板 {name}"))?;
        let pattern = self
            .text
            .get(name)
            .with_context(|| format!("未找到模板 {name}"))?;
        if spec.supports_split() {
            Ok(split_pattern(pattern))
        } else {
            Ok(vec![pattern.as_str()])
        }
    }

    /// Render a single pre-split segment of template `name` with a typed resolver.
    pub fn render_segment_with(
        &self,
        name: &str,
        segment: &str,
        mut resolve: impl FnMut(&str) -> Result<FieldValue>,
    ) -> Result<Vec<OutboundPart>> {
        let spec = Catalog::global()
            .get(name)
            .with_context(|| format!("未找到模板 {name}"))?;
        render_outbound_segment(spec, segment, self.omit_empty_json, &mut resolve)
    }

    /// Render a single pre-split segment as plain text (for chunked `<content>` framing).
    pub fn render_text_segment_with(
        &self,
        name: &str,
        segment: &str,
        mut resolve: impl FnMut(&str) -> Result<FieldValue>,
    ) -> Result<String> {
        let spec = Catalog::global()
            .get(name)
            .with_context(|| format!("未找到模板 {name}"))?;
        render_pattern(spec, segment, self.omit_empty_json, &mut |key| {
            match resolve(key)? {
                FieldValue::Value(v) => Ok(v),
                FieldValue::Attachment(_) => Ok(Value::Null),
            }
        })
    }

    /// Render an outbound template into independent text & attachment parts.
    pub fn render_outbound_with(
        &self,
        name: &str,
        mut resolve: impl FnMut(&str) -> Result<FieldValue>,
    ) -> Result<Vec<OutboundPart>> {
        let spec = Catalog::global()
            .get(name)
            .with_context(|| format!("未找到模板 {name}"))?;
        let pattern = self
            .text
            .get(name)
            .with_context(|| format!("未找到模板 {name}"))?;
        let segments = if spec.supports_split() {
            split_pattern(pattern)
        } else {
            vec![pattern.as_str()]
        };
        let mut out = Vec::with_capacity(segments.len());
        for segment in segments {
            if segment.is_empty() {
                continue;
            }
            out.extend(render_outbound_segment(
                spec,
                segment,
                self.omit_empty_json,
                &mut resolve,
            )?);
        }
        Ok(out)
    }

    /// Plain string-value substitution shared by prompt builders and tests.
    pub fn render(&self, name: &str, values: &[(&str, &str)]) -> Result<String> {
        self.render_with(name, |key| {
            let v = values
                .iter()
                .find(|(k, _)| *k == key)
                .with_context(|| format!("{name} 缺少 <{key}>"))?;
            Ok(json!(v.1))
        })
    }

    /// Single-pass expansion with typed JSON values and lazy resolution in template order.
    pub fn render_with(
        &self,
        name: &str,
        mut resolve: impl FnMut(&str) -> Result<Value>,
    ) -> Result<String> {
        let spec = Catalog::global()
            .get(name)
            .with_context(|| format!("未找到模板 {name}"))?;
        let pattern = self
            .text
            .get(name)
            .with_context(|| format!("未找到模板 {name}"))?;
        if spec.supports_split() && pattern.contains(SPLIT_TOKEN) {
            let parts = self.render_outbound_with(name, |key| Ok(FieldValue::Value(resolve(key)?)))?;
            let texts: Vec<_> = parts
                .into_iter()
                .filter_map(|p| match p {
                    OutboundPart::Text(t) => Some(t),
                    OutboundPart::Attachment(_) => None,
                })
                .collect();
            return Ok(texts.join("\n"));
        }
        render_pattern(spec, pattern, self.omit_empty_json, &mut resolve)
    }
}

fn split_pattern(pattern: &str) -> Vec<&str> {
    if !pattern.contains(SPLIT_TOKEN) {
        return vec![pattern];
    }
    pattern
        .split(SPLIT_TOKEN)
        .map(|part| part.trim_matches(['\r', '\n']))
        .collect()
}

fn flush_text(lines: &mut Vec<String>, out: &mut Vec<OutboundPart>) {
    if lines.is_empty() {
        return;
    }
    let joined = lines.join("\n");
    lines.clear();
    let trimmed = joined.trim_matches('\n');
    if !trimmed.is_empty() {
        out.push(OutboundPart::Text(trimmed.to_owned()));
    }
}

fn render_outbound_segment(
    spec: &TemplateSpec,
    segment: &str,
    omit_empty_json: bool,
    resolve: &mut impl FnMut(&str) -> Result<FieldValue>,
) -> Result<Vec<OutboundPart>> {
    let mut parts = Vec::new();
    let mut text_lines = Vec::new();
    for line in segment.lines() {
        if is_json_row(line) {
            let rendered = render_pattern(spec, line, omit_empty_json, &mut |key| {
                match resolve(key)? {
                    FieldValue::Value(v) => Ok(v),
                    FieldValue::Attachment(_) => Ok(Value::Null),
                }
            })?;
            if !rendered.is_empty() {
                text_lines.push(rendered);
            }
            continue;
        }
        let mut buf = String::new();
        let mut at = 0;
        let (mut omitted, mut supplied, mut had_attachment) = (false, false, false);
        for caps in OUTBOUND_MARKER.captures_iter(line) {
            let marker = caps.get(0).unwrap();
            buf.push_str(&line[at..marker.start()]);
            if let Some(key_match) = caps.get(1) {
                match resolve(key_match.as_str())? {
                    FieldValue::Value(value) => {
                        if value.is_null() || value.as_array().is_some_and(Vec::is_empty) {
                            omitted = true;
                        } else {
                            supplied = true;
                            match value {
                                Value::String(s) => buf.push_str(&s),
                                v => buf.push_str(&v.to_string()),
                            }
                        }
                    }
                    FieldValue::Attachment(opt_path) => {
                        had_attachment = true;
                        if let Some(path) = opt_path.filter(|p| !p.trim().is_empty()) {
                            if !buf.trim().is_empty() {
                                text_lines.push(std::mem::take(&mut buf));
                            } else {
                                buf.clear();
                            }
                            flush_text(&mut text_lines, &mut parts);
                            parts.push(OutboundPart::Attachment(path));
                        } else {
                            omitted = true;
                        }
                    }
                }
            } else if let Some(file_match) = caps.get(2) {
                had_attachment = true;
                let path = file_match.as_str().trim();
                if !path.is_empty() {
                    if !buf.trim().is_empty() {
                        text_lines.push(std::mem::take(&mut buf));
                    } else {
                        buf.clear();
                    }
                    flush_text(&mut text_lines, &mut parts);
                    parts.push(OutboundPart::Attachment(path.to_owned()));
                }
            }
            at = marker.end();
        }
        let tail = &line[at..];
        if !had_attachment {
            if !omitted || supplied {
                buf.push_str(tail);
                if !buf.is_empty() || line.is_empty() {
                    text_lines.push(buf);
                }
            }
        } else {
            buf.push_str(tail);
            if !buf.trim().is_empty() {
                text_lines.push(buf);
            }
        }
    }
    flush_text(&mut text_lines, &mut parts);
    Ok(parts)
}

fn render_pattern(
    spec: &TemplateSpec,
    pattern: &str,
    omit_empty_json: bool,
    resolve: &mut impl FnMut(&str) -> Result<Value>,
) -> Result<String> {
    let mut lines = Vec::new();
    for line in pattern.lines() {
        let is_json = is_json_row(line);
        let mut out = String::new();
        let mut at = 0;
        let (mut omitted, mut supplied) = (false, false);
        for caps in TOKEN.captures_iter(line) {
            let token = caps.get(0).unwrap();
            let key = &caps[1];
            out.push_str(&line[at..token.start()]);
            let value = resolve(key)?;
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
            if is_json && omit_empty_json {
                let mut row = serde_json::from_str::<Value>(&out)?;
                if !prune(&mut row) {
                    continue;
                }
                out = row.to_string();
            }
            if !out.is_empty() || line.is_empty() {
                lines.push(out);
            }
        }
    }
    let output = lines.join("\n");
    if spec.structured {
        return Ok(output.trim_matches('\n').to_owned());
    }
    Ok(output)
}

fn validate_body(spec: &TemplateSpec, body: &str) -> Result<()> {
    let name = &spec.key;
    for caps in TOKEN.captures_iter(body) {
        let var = &caps[1];
        ensure!(spec.allows(var), "{name} 不支持 {}", &caps[0]);
    }
    let remainder = TOKEN.replace_all(body, "");
    let remainder = BRIDGE_ACTION_TAG.replace_all(&remainder, "");
    ensure!(
        !remainder
            .split('<')
            .skip(1)
            .any(|s| s.starts_with(|c: char| c.is_ascii_alphabetic())),
        "{name} 包含无效占位符"
    );
    for key in &spec.required {
        ensure!(
            body.matches(&format!("<{key}>")).count() == 1,
            "{name} 应恰好包含一个 <{key}>"
        );
    }
    let segments = if spec.supports_split() {
        split_pattern(body)
    } else {
        vec![body]
    };
    for segment in segments {
        for line in segment.lines().filter(|l| is_json_row(l)) {
            let probe = TOKEN.replace_all(line, "null");
            serde_json::from_str::<Value>(&probe)
                .with_context(|| format!("{name} 的 JSON 行不完整"))?;
            ensure!(!line.contains("\"<"), "{name} 的 JSON 占位符无需引号");
            ensure!(
                !line.contains(SPLIT_TOKEN) && !line.contains(MESSAGE_SPLIT),
                "{name} 的 JSON 行内不能使用 <{MESSAGE_SPLIT}>"
            );
        }
    }
    Ok(())
}

pub(crate) fn is_json_row(line: &str) -> bool {
    let line = line.trim_start();
    line.starts_with('{') && (TOKEN.is_match(line) || line == "{}")
}

fn probe_value(var: &str) -> Value {
    match var {
        "session.materials" | "session.messages" => json!(["示例"]),
        "image.index" => json!(1),
        _ => json!("示例"),
    }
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
