//! Edit one scalar in the standalone 2.0 template file. YAML deserialization
//! checks meaning; byte ranges preserve the surrounding text and comments.
use crate::{
    model::Roles,
    templates::{OMIT_EMPTY_JSON, Templates},
};
use anyhow::{Context, Result, ensure};
use regex::Regex;
use std::{
    collections::BTreeMap,
    fs::{self, File},
    io::Write,
    path::{Path, PathBuf},
    sync::LazyLock,
};

pub struct Editor {
    path: PathBuf,
    source: String,
    values: BTreeMap<String, String>,
    spans: BTreeMap<String, Span>,
}

struct Span {
    line_start: usize,
    start: usize,
    comment: String,
    end: usize,
}

impl Editor {
    pub fn load(path: &Path) -> Result<Self> {
        let source = fs::read_to_string(path).context("无法读取独立模板文件")?;
        Self::parse(std::path::absolute(path)?, source)
    }

    fn parse(path: PathBuf, source: String) -> Result<Self> {
        let map: serde_yaml_ng::Mapping =
            serde_yaml_ng::from_str(&source).context("独立模板 YAML 格式错误")?;
        let mut values = BTreeMap::new();
        for (key, value) in &map {
            let key = key.as_str().context("模板名称必须是文本")?;
            if key == OMIT_EMPTY_JSON
                && let Some(b) = value.as_bool()
            {
                values.insert(key.to_owned(), b.to_string());
                continue;
            }
            let body = value
                .as_str()
                .with_context(|| format!("{key} 必须是文本，请使用独立模板文件"))?;
            values.insert(key.to_owned(), body.to_owned());
        }
        let mut prompts = values.clone();
        prompts.retain(|key, _| !Roles::is_valid_role_key(key));
        Templates::new(&prompts)?;
        let spans = locate(&source, &values)?;
        ensure!(
            spans.keys().eq(values.keys()),
            "模板须为顶层的 名称: 正文 或 名称: |-"
        );
        Ok(Self {
            path,
            source,
            values,
            spans,
        })
    }

    pub fn body(&self, key: &str) -> Option<&str> {
        self.values.get(key).map(String::as_str)
    }

    pub fn omit_empty_json(&self) -> bool {
        self.body(OMIT_EMPTY_JSON) != Some("false")
    }

    pub fn validate(&self, key: &str, text: &str) -> Result<()> {
        self.updated(key, text).map(drop)
    }

    fn updated(&self, key: &str, text: &str) -> Result<Self> {
        let mut source = self.source.clone();
        let newline = if source.contains("\r\n") {
            "\r\n"
        } else {
            "\n"
        };
        let text = text.replace("\r\n", "\n").replace('\r', "\n");
        let scalar = |comment: &str, following: &str| {
            if key == OMIT_EMPTY_JSON {
                let flag = text
                    .parse::<bool>()
                    .context("omit_empty_json 应为 true 或 false")?;
                Ok(format!("{flag}{comment}"))
            } else {
                encode(&text, comment, newline, following)
            }
        };
        if self.body(key) != Some(&text) {
            if let Some(span) = self.spans.get(key) {
                let scalar = scalar(&span.comment, &source[span.end..])?;
                source.replace_range(span.start..span.end, &scalar);
            } else {
                if !source.ends_with('\n') {
                    source.push_str(newline);
                }
                source.push_str(&format!("{key}: {}{newline}", scalar("", "")?));
            }
        }
        let next = Self::parse(self.path.clone(), source)?;
        let mut expected = self.values.clone();
        expected.insert(key.to_owned(), text);
        ensure!(
            next.values == expected,
            "{key} 无法无损保存，请检查正文格式"
        );
        Ok(next)
    }

    pub fn save(&mut self, key: &str, text: &str) -> Result<()> {
        let next = self.updated(key, text)?;
        self.write_next(next)
    }

    pub fn remove(&mut self, key: &str) -> Result<()> {
        let Some(span) = self.spans.get(key) else {
            return self.check_unchanged();
        };
        let mut source = self.source.clone();
        let mut end = span.end;
        if source[end..].starts_with("\r\n") {
            end += 2;
        } else if source[end..].starts_with('\n') {
            end += 1;
        }
        source.replace_range(span.line_start..end, "");
        let next = Self::parse(self.path.clone(), source)?;
        self.write_next(next)
    }

    fn write_next(&mut self, next: Self) -> Result<()> {
        if next.source == self.source {
            return self.check_unchanged();
        }

        // Use a sibling file so a failed write never truncates the original.
        let mut name = self.path.as_os_str().to_owned();
        name.push(".tmp");
        let temp = PathBuf::from(name);
        let mut file = File::create_new(&temp)
            .context("无法新建模板临时文件，请检查目录或已有的 .tmp 文件")?;
        let result = (|| -> Result<()> {
            file.write_all(next.source.as_bytes())
                .context("写入模板失败")?;
            file.sync_all().context("同步模板失败")?;
            drop(file);
            self.check_unchanged()?;
            fs::rename(&temp, &self.path).context("无法替换模板文件")?;
            Ok(())
        })();
        if result.is_err() {
            let _ = fs::remove_file(&temp);
        }
        result?;
        *self = next;
        Ok(())
    }

    pub fn check_unchanged(&self) -> Result<()> {
        let bytes = fs::read(&self.path).context("无法重新读取模板文件")?;
        ensure!(
            bytes == self.source.as_bytes(),
            "模板文件已在外部修改，请重新加载后再保存"
        );
        Ok(())
    }
}

// The fifth-edition file uses literal blocks. Also allow one-line strings,
// including quoted '#' characters before a real end-of-line comment.
fn locate(source: &str, values: &BTreeMap<String, String>) -> Result<BTreeMap<String, Span>> {
    static HEADER: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"^([a-z][a-z0-9_.]*):[ \t]+",
            r#"(\|2?-?|"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^"'!&*|> \t].*?)"#,
            r"([ \t]+#.*|[ \t]*)$",
        ))
        .unwrap()
    });
    let body = source.strip_prefix('\u{feff}').unwrap_or(source);
    let mut offset = source.len() - body.len();
    let mut spans = BTreeMap::new();
    let mut lines = body.split_inclusive('\n').enumerate();
    while let Some((index, line)) = lines.next() {
        let start = offset;
        offset += line.len();
        let line = line.trim_end_matches(['\n', '\r']);
        if line.trim().is_empty() || line.trim_start().starts_with('#') {
            continue;
        }
        let caps = HEADER
            .captures(line)
            .with_context(|| format!("第 {} 行只支持 名称: |- 或单行文本", index + 1))?;
        let key = &caps[1];
        let mut end = start + line.len();
        if caps[2].starts_with('|') {
            // The YAML parser already knows which blank lines and indented
            // comments belong to this literal and which follow it.
            let value = values.get(key).context("未识别到模板正文")?;
            for _ in value.lines() {
                let (_, row) = lines.next().context("模板行数与正文不符")?;
                ensure!(
                    row.starts_with(' ') || row.trim().is_empty(),
                    "{key} 的正文缩进不正确"
                );
                end = offset + row.trim_end_matches(['\n', '\r']).len();
                offset += row.len();
            }
        }
        spans.insert(
            key.to_owned(),
            Span {
                line_start: start,
                start: start + caps.get(2).unwrap().start(),
                comment: caps[3].to_owned(),
                end,
            },
        );
    }
    Ok(spans)
}

fn encode(text: &str, comment: &str, newline: &str, following: &str) -> Result<String> {
    // A literal may eat the next indented comment or strip trailing newlines.
    let indented_comment = following
        .lines()
        .find(|row| !row.trim().is_empty())
        .is_some_and(|row| row.starts_with(' '));
    if text.ends_with('\n') || indented_comment {
        return Ok(format!("{}{comment}", serde_json::to_string(text)?));
    }
    let style = if text.trim_start_matches('\n').starts_with(' ') {
        "|2-"
    } else {
        "|-"
    };
    let mut scalar = format!("{style}{comment}");
    for line in text.split_terminator('\n') {
        scalar.push_str(newline);
        if !line.is_empty() {
            scalar.push_str("  ");
            scalar.push_str(line);
        }
    }
    Ok(scalar)
}
