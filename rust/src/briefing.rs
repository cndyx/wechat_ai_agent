//! Freeze the pending journal for one report. No retries, sends or byte cursors.
use crate::config::{BRIEFING, Config};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, FixedOffset};
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    fs::{self, File},
    io::{BufRead, BufReader, BufWriter, ErrorKind, Read, Write},
    path::{Path, PathBuf},
    time::SystemTime,
};

/// Dropping this value cancels the snapshot. Only finish consumes local records.
#[derive(Debug)]
pub struct Snapshot {
    pub range_file: PathBuf,
    pub records: usize,
    copies: Vec<PathBuf>,
    local: PathBuf,
    state_file: PathBuf,
    start: String,
    end: String,
}

impl Drop for Snapshot {
    fn drop(&mut self) {
        for copy in &self.copies {
            let _ = fs::remove_file(copy);
        }
        let _ = fs::remove_file(&self.range_file);
        // A completed report keeps its directory.
        let _ = fs::remove_dir(self.range_file.parent().unwrap());
    }
}

fn state(path: &Path) -> Result<Value> {
    match fs::read(path) {
        Ok(bytes) => {
            let state: Value = serde_json::from_slice(&bytes)?;
            ensure!(state.is_object(), "简报状态文件格式错误");
            Ok(state)
        }
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(json!({})),
        Err(e) => Err(e.into()),
    }
}

fn replace(path: &Path, bytes: &[u8]) -> Result<()> {
    let temp = path.with_extension("tmp");
    fs::write(&temp, bytes)?;
    fs::rename(temp, path)?;
    Ok(())
}

fn recorded_at(record: &Value) -> Result<DateTime<FixedOffset>> {
    Ok(DateTime::parse_from_rfc3339(
        record["recorded_at"]
            .as_str()
            .context("日志缺少 recorded_at")?,
    )?)
}

fn freeze(
    journal: &Path,
    target: &Path,
    local_account: Option<&str>,
    start: DateTime<FixedOffset>,
    end: DateTime<FixedOffset>,
) -> Result<(Value, usize)> {
    let file = File::open(journal)?;
    let size = file.metadata()?.len();
    let mut reader = BufReader::new(file.take(size));
    let mut line = Vec::new();
    reader.read_until(b'\n', &mut line)?;
    let header: Value = serde_json::from_slice(&line)?;
    ensure!(
        header["type"] == "journal_start" && line.ends_with(b"\n"),
        "日志头无效"
    );
    let account = header["account"].as_str().context("日志缺少账号")?;
    if let Some(expected) = local_account {
        ensure!(expected == account, "本地简报日志属于其他账号");
    }
    let since = recorded_at(&header)?;
    let mut writer = BufWriter::new(File::create_new(target)?);
    writer.write_all(&line)?;
    let mut count = 0;
    loop {
        line.clear();
        reader.read_until(b'\n', &mut line)?;
        if !line.ends_with(b"\n") {
            break;
        }
        let timestamp = recorded_at(&serde_json::from_slice(&line)?)?;
        // All local unconsumed lines are pending, even if they arrived after
        // the previous snapshot with a timestamp before its cutoff.
        if timestamp <= end && (local_account.is_some() || timestamp > start) {
            writer.write_all(&line)?;
            count += 1;
        }
    }
    writer.flush()?;
    Ok((
        json!({"journal":journal,"file":target,"account":account,
        "recorded_since":since.to_rfc3339(),"records":count}),
        count,
    ))
}

/// start is the initial range. An existing report cutoff takes precedence.
pub fn snapshot(config: &Config, start: &str, end: &str) -> Result<Snapshot> {
    let base = config.state_dir.join("briefings");
    let state_file = base.join("state.json");
    let saved = state(&state_file)?;
    let start = saved["cutoff"]
        .as_str()
        .or_else(|| saved["start"].as_str())
        .unwrap_or(start);
    let lower = DateTime::parse_from_rfc3339(start)?;
    let upper = DateTime::parse_from_rfc3339(end)?;
    ensure!(lower <= upper, "简报截止时间早于开始时间");
    let stamp = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)?
        .as_nanos();
    let directory = base.join(format!("{}-{stamp:x}", upper.format("%Y%m%d-%H%M%S")));
    fs::create_dir_all(&base)?;
    fs::create_dir(&directory)?;
    let local = config.state_dir.join("messages.jsonl");
    let mut snap = Snapshot {
        range_file: directory.join("range.json"),
        records: 0,
        copies: Vec::new(),
        local: local.clone(),
        state_file,
        start: start.into(),
        end: end.into(),
    };
    let mut seen = HashSet::new();
    let mut sources = vec![];
    let mut gaps = vec![];
    let mut read_errors = false;
    let paths = std::iter::once(&local).chain(&config.daily_briefing.additional_histories);
    for (i, path) in paths.enumerate() {
        if !seen.insert(path.canonicalize().unwrap_or_else(|_| path.to_owned())) {
            continue;
        }
        let copy = directory.join(format!("messages-{}.jsonl", i + 1));
        snap.copies.push(copy.clone());
        let account = (i == 0).then_some(config.account.as_str());
        match freeze(path, &copy, account, lower, upper) {
            Ok((source, count)) => {
                let since = source["recorded_since"].as_str().unwrap();
                if DateTime::parse_from_rfc3339(since)? > lower {
                    gaps.push(format!("{} 从 {since} 开始记录", path.display()));
                }
                snap.records += count;
                sources.push(source);
            }
            Err(e) if i == 0 => return Err(e.context("无法读取本地简报日志")),
            Err(e) => {
                gaps.push(format!("{} 读取失败（{e}）", path.display()));
                read_errors = true;
            }
        }
    }
    let configured: Vec<_> = config
        .sources
        .iter()
        .filter(|s| s.id != BRIEFING)
        .map(|s| json!({"conversation":s.id,"label":s.label}))
        .collect();
    let manifest = json!({
        "start":start,"end":end,"sources":sources,"gaps":gaps,"records":snap.records,
        "read_errors":read_errors,"configured_sources":configured,
        "coverage_note":"仅覆盖 Bridge 实际记录的消息。同一 event_id 的接收、附件、回复和投递属于同一处理过程。"
    });
    fs::write(&snap.range_file, serde_json::to_vec_pretty(&manifest)?)?;
    Ok(snap)
}

// Called by the journal owner's event loop. Preserve the header, unfinished
// tail, later appends and any duplicate lines beyond those actually copied.
fn consume(local: &Path, copy: &Path) -> Result<()> {
    let frozen = fs::read(copy)?;
    let mut copied = frozen.split_inclusive(|&b| b == b'\n');
    let header = copied.next().context("快照缺少日志头")?;
    let mut counts = HashMap::new();
    for line in copied {
        *counts.entry(line).or_insert(0usize) += 1;
    }
    if counts.is_empty() {
        return Ok(());
    }
    let current = fs::read(local)?;
    let mut lines = current.split_inclusive(|&b| b == b'\n');
    ensure!(lines.next() == Some(header), "生成期间简报日志已更换");
    let mut remaining = header.to_vec();
    for line in lines {
        if let Some(count) = counts.get_mut(line)
            && *count > 0
        {
            *count -= 1;
        } else {
            remaining.extend_from_slice(line);
        }
    }
    replace(local, &remaining)
}

impl Snapshot {
    pub fn finish(self, report: &str, native_id: &str) -> Result<PathBuf> {
        let report = report.trim();
        ensure!(
            !report.is_empty() && report != "[[NO_REPLY]]",
            "简报正文为空"
        );
        let path = self.range_file.with_file_name("briefing.md");
        let mut saved = state(&self.state_file)?;
        fs::write(&path, report)?;
        consume(&self.local, &self.copies[0])?;
        if !saved["start"].is_string() {
            saved["start"] = json!(self.start);
        }
        saved["cutoff"] = json!(self.end);
        saved["session_id"] = json!(native_id);
        saved["status"] = json!("已生成");
        saved["delivery"] = json!("尚未发送");
        saved["report"] = json!(path);
        replace(&self.state_file, &serde_json::to_vec_pretty(&saved)?)?;
        Ok(path)
    }
}

/// Delivery may fail after a successful report. Never consume the batch again.
pub fn delivered(config: &Config, status: &str) -> Result<()> {
    let path = config.state_dir.join("briefings/state.json");
    let mut saved = state(&path)?;
    ensure!(saved["report"].is_string(), "没有已保存的简报");
    saved["delivery"] = json!(status);
    replace(&path, &serde_json::to_vec_pretty(&saved)?)
}
