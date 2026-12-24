use bridge::briefing::{delivered, snapshot};
use bridge::config::Config;
use serde_json::{Value, json};
use std::{fs, io::Write, path::Path};

const BEFORE: &str = "2026-12-03T18:00:00+08:00";
const START: &str = "2026-12-03T19:00:00+08:00";
const END: &str = "2026-12-03T20:00:00.000002+08:00";
const AFTER: &str = "2026-12-03T21:00:00+08:00";

fn config(dir: &Path) -> Config {
    Config::parse(
        r#"
account: test
personal_wechat_send: false
state_dir: state
sources:
  - {id: "ilink:demo:test", label: 测试 iLink, ilink_account: demo}
daily_briefing:
  recipients: ["ilink:demo:test"]
"#,
        dir,
    )
    .unwrap()
}

fn journal(path: &Path, account: &str) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let header = json!({"type":"journal_start","recorded_at":BEFORE,"account":account});
    fs::write(path, format!("{header}\r\n")).unwrap();
}

fn append(path: &Path, at: &str, content: &str) {
    let row = json!({"recorded_at":at,"type":"received","content":content});
    writeln!(
        fs::OpenOptions::new().append(true).open(path).unwrap(),
        "{row}"
    )
    .unwrap();
}

fn read(path: &Path) -> Value {
    serde_json::from_slice(&fs::read(path).unwrap()).unwrap()
}

#[test]
fn freeze_pending_and_external_range_then_consume_exact_local_multiplicity() {
    let temp = tempfile::tempdir().unwrap();
    let mut cfg = config(temp.path());
    let local = cfg.state_dir.join("messages.jsonl");
    let extra = temp.path().join("external.jsonl");
    cfg.daily_briefing.additional_histories = vec![extra.clone(), local.clone(), extra.clone()];
    journal(&local, "test");
    journal(&extra, "other");
    append(&local, BEFORE, "尚未提交");
    append(&local, END, "相同一行");
    append(&local, AFTER, "超出上限");
    append(&extra, START, "恰好是起点");
    append(&extra, "2026-12-03T12:00:00.000001Z", "在期间内");
    append(&extra, "2026-12-03T12:00:00.000003Z", "晚一微秒");
    let original = fs::read(&extra).unwrap();
    let snap = snapshot(&cfg, START, END).unwrap();
    let manifest = read(&snap.range_file);
    let range = snap.range_file.clone();
    assert_eq!(snap.records, 3);
    assert_eq!(manifest["records"], 3);
    assert_eq!(manifest["read_errors"], false);
    assert_eq!(manifest["configured_sources"][0]["label"], "测试 iLink");
    let sources = manifest["sources"].as_array().unwrap();
    assert_eq!(sources.len(), 2);
    let first = fs::read_to_string(sources[0]["file"].as_str().unwrap()).unwrap();
    let second = fs::read_to_string(sources[1]["file"].as_str().unwrap()).unwrap();
    assert!(first.contains("尚未提交") && !first.contains("超出上限"));
    assert!(
        second.contains("在期间内")
            && !second.contains("恰好是起点")
            && !second.contains("晚一微秒")
    );
    append(&local, END, "相同一行");
    append(&local, START, "生成期间新到");
    let tail = b"{\"unfinished\":\"\xe6";
    fs::OpenOptions::new()
        .append(true)
        .open(&local)
        .unwrap()
        .write_all(tail)
        .unwrap();
    let report = snap.finish(" 今日简报 ", "session-1").unwrap();
    assert_eq!(fs::read_to_string(&report).unwrap(), "今日简报");
    assert!(!range.exists());
    assert_eq!(fs::read_dir(report.parent().unwrap()).unwrap().count(), 1);
    assert_eq!(fs::read(&extra).unwrap(), original);
    let pending = fs::read(&local).unwrap();
    assert!(pending.ends_with(tail));
    let text = String::from_utf8_lossy(&pending);
    assert!(text.lines().next().unwrap().contains("journal_start"));
    assert!(text.contains("超出上限") && text.contains("生成期间新到"));
    assert!(!text.contains("尚未提交"));
    assert_eq!(text.matches("相同一行").count(), 1);
}

#[test]
fn report_and_progress_survive_delivery_failure_and_new_snapshot_uses_last_cutoff() {
    let temp = tempfile::tempdir().unwrap();
    let mut cfg = config(temp.path());
    let local = cfg.state_dir.join("messages.jsonl");
    let saved = cfg.state_dir.join("briefings/state.json");
    journal(&local, "test");
    append(&local, START, "本批");
    cfg.daily_briefing.additional_histories = vec![temp.path().join("missing.jsonl")];
    let snap = snapshot(&cfg, START, END).unwrap();
    let manifest = read(&snap.range_file);
    assert_eq!(manifest["read_errors"], true);
    assert!(
        manifest["gaps"][0]
            .as_str()
            .unwrap()
            .contains("missing.jsonl")
    );
    let report = snap.finish("第一份报告", "session-1").unwrap();
    append(&local, BEFORE, "迟到的记录");
    delivered(&cfg, "failed").unwrap();
    let state = read(&saved);
    assert_eq!(state["cutoff"], END);
    assert_eq!(state["session_id"], "session-1");
    assert_eq!(state["delivery"], "failed");
    assert!(state.get("cursors").is_none());
    assert_eq!(fs::read_to_string(&report).unwrap(), "第一份报告");
    let second = snapshot(&cfg, START, AFTER).unwrap();
    assert_eq!(read(&second.range_file)["start"], END);
    assert_eq!(second.records, 1);
    second.finish("第二份报告", "session-1").unwrap();
    assert_eq!(read(&saved)["cutoff"], AFTER);
    assert!(!fs::read_to_string(local).unwrap().contains("迟到的记录"));
}

#[test]
fn cancellation_empty_and_unsavable_reports_preserve_local_journal_and_cutoff() {
    let temp = tempfile::tempdir().unwrap();
    let cfg = config(temp.path());
    let local = cfg.state_dir.join("messages.jsonl");
    let saved = cfg.state_dir.join("briefings/state.json");
    journal(&local, "test");
    snapshot(&cfg, BEFORE, START)
        .unwrap()
        .finish("上一份", "thread")
        .unwrap();
    let original_state = fs::read(&saved).unwrap();
    append(&local, END, "交付之前");
    let snap = snapshot(&cfg, BEFORE, END).unwrap();
    let range = snap.range_file.clone();
    append(&local, END, "生成期间");
    let original = fs::read(&local).unwrap();
    drop(snap);
    assert!(!range.parent().unwrap().exists());
    for text in ["  ", "[[NO_REPLY]]", "模拟报告保存失败"] {
        let snap = snapshot(&cfg, START, END).unwrap();
        let range = snap.range_file.clone();
        if text.starts_with("模拟") {
            fs::create_dir(range.with_file_name("briefing.md")).unwrap();
        }
        assert!(snap.finish(text, "thread").is_err());
        assert!(!range.exists() && !range.with_file_name("messages-1.jsonl").exists());
        assert_eq!(fs::read(&local).unwrap(), original);
        assert_eq!(fs::read(&saved).unwrap(), original_state);
    }
}

#[test]
fn bad_local_history_cannot_be_consumed() {
    let temp = tempfile::tempdir().unwrap();
    let cfg = config(temp.path());
    let local = cfg.state_dir.join("messages.jsonl");
    journal(&local, "other");
    let original = fs::read(&local).unwrap();
    assert!(snapshot(&cfg, START, END).is_err());
    assert_eq!(fs::read(&local).unwrap(), original);
    assert_eq!(
        fs::read_dir(cfg.state_dir.join("briefings"))
            .unwrap()
            .count(),
        0
    );
}
