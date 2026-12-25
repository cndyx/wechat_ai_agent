//! Virtual channel scheduler (Daily Beijing-time trigger, Health patrol + cooldown)
//! and lightweight file-based control IPC between `bridge-ui`/`bridge trigger` and `Runner`.
use crate::{
    config::Config,
    model::{TriggerConfig, VIRTUAL_BRIEFING, VIRTUAL_SELF_OPS, VirtualChannel},
};
use anyhow::{Context, Result};
use chrono::{DateTime, FixedOffset, Timelike};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    fs,
    io::ErrorKind,
    path::{Path, PathBuf},
    time::{SystemTime, UNIX_EPOCH},
};

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct VirtualChannelState {
    #[serde(default)]
    pub last_run_at: String,
    #[serde(default)]
    pub last_run_date: String,
    #[serde(default)]
    pub last_status: String,
    #[serde(default)]
    pub last_summary: String,
    #[serde(default)]
    pub delivery_count: usize,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct VirtualStateFile {
    #[serde(default)]
    pub channels: BTreeMap<String, VirtualChannelState>,
}

impl VirtualStateFile {
    pub fn load(state_dir: &Path) -> Result<Self> {
        let path = state_dir.join("virtual_state.json");
        match fs::read(&path) {
            Ok(bytes) => serde_json::from_slice(&bytes)
                .with_context(|| format!("无法解析虚拟会话状态 · {}", path.display())),
            Err(e) if e.kind() == ErrorKind::NotFound => Ok(Self::default()),
            Err(e) => Err(e).with_context(|| format!("无法读取虚拟会话状态 · {}", path.display())),
        }
    }

    pub fn save(&self, state_dir: &Path) -> Result<()> {
        fs::create_dir_all(state_dir)?;
        let path = state_dir.join("virtual_state.json");
        let tmp = path.with_extension("tmp");
        fs::write(&tmp, serde_json::to_vec_pretty(self)?)?;
        fs::rename(tmp, path)?;
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
pub enum ControlRequest {
    TriggerVirtual {
        id: String,
        #[serde(default)]
        reason: String,
    },
    ResetSession {
        id: String,
    },
    ReloadConfig,
}

pub fn enqueue_control(state_dir: &Path, request: &ControlRequest) -> Result<PathBuf> {
    let dir = state_dir.join("control");
    fs::create_dir_all(&dir)?;
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let pid = std::process::id();
    let path = dir.join(format!("{nanos:020}-{pid}.json"));
    let tmp = dir.join(format!("{nanos:020}-{pid}.tmp"));
    fs::write(&tmp, serde_json::to_vec(request)?)?;
    fs::rename(&tmp, &path)?;
    Ok(path)
}

pub fn drain_controls(state_dir: &Path) -> Vec<ControlRequest> {
    let dir = state_dir.join("control");
    let Ok(entries) = fs::read_dir(&dir) else {
        return Vec::new();
    };
    let mut files: Vec<PathBuf> = entries
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("json"))
        .collect();
    files.sort();
    let mut requests = Vec::new();
    for path in files {
        if let Ok(bytes) = fs::read(&path)
            && let Ok(req) = serde_json::from_slice::<ControlRequest>(&bytes)
        {
            requests.push(req);
        }
        let _ = fs::remove_file(&path);
    }
    requests
}

#[derive(Clone, Debug, PartialEq)]
pub struct DueVirtualRun {
    pub id: String,
    pub trigger_kind: &'static str,
    pub prompt: String,
}

pub struct Scheduler {
    state_dir: PathBuf,
    state: VirtualStateFile,
    last_health_check: BTreeMap<String, u64>,
    last_health_alert: BTreeMap<String, u64>,
}

fn beijing_time(unix_secs: u64) -> DateTime<FixedOffset> {
    let tz = FixedOffset::east_opt(8 * 3600).unwrap();
    DateTime::from_timestamp(unix_secs as i64, 0)
        .unwrap_or_default()
        .with_timezone(&tz)
}

pub fn format_beijing(unix_secs: u64) -> String {
    beijing_time(unix_secs).format("%Y-%m-%d %H:%M:%S").to_string()
}

fn parse_hhmm(raw: &str) -> Option<(u32, u32)> {
    let (h, m) = raw.trim().split_once(':')?;
    let hour: u32 = h.parse().ok()?;
    let minute: u32 = m.parse().ok()?;
    (hour < 24 && minute < 60).then_some((hour, minute))
}

pub fn build_virtual_prompt(
    vc: &VirtualChannel,
    reason: &str,
    anomalies: &[String],
    now_unix: u64,
) -> String {
    let now_str = format_beijing(now_unix);
    let mut lines = vec![format!("触发时间：{now_str}（北京时间）")];
    if !reason.trim().is_empty() {
        lines.push(format!("触发原因：{}", reason.trim()));
    }
    if !anomalies.is_empty() {
        lines.push("运行期观察到的异常：".into());
        for item in anomalies {
            lines.push(format!("- {item}"));
        }
    }
    match vc.id.as_str() {
        VIRTUAL_BRIEFING => {
            lines.push(
                "请汇总今日重要进展、待跟进事项与风险，形成简洁清晰的简报。如今日确实无值得汇报的新进展，可仅输出 <bridge:no_reply/> 保持静默。"
                    .into(),
            );
        }
        VIRTUAL_SELF_OPS => {
            lines.push(
                "请结合以上运行状态与日志进行巡检。如发现需要管理员介入的异常，请给出简明诊断与建议；如一切正常，请仅输出 <bridge:no_reply/> 保持静默。"
                    .into(),
            );
        }
        _ => {
            lines.push(
                "请按本虚拟会话的职责执行本次任务；若无需通知任何人，请仅输出 <bridge:no_reply/>。"
                    .into(),
            );
        }
    }
    lines.join("\n")
}

impl Scheduler {
    pub fn load(state_dir: &Path) -> Result<Self> {
        Ok(Self {
            state_dir: state_dir.to_owned(),
            state: VirtualStateFile::load(state_dir)?,
            last_health_check: BTreeMap::new(),
            last_health_alert: BTreeMap::new(),
        })
    }

    pub fn state(&self) -> &VirtualStateFile {
        &self.state
    }

    pub fn poll_due(
        &mut self,
        config: &Config,
        now_unix: u64,
        anomalies: &[String],
    ) -> Vec<DueVirtualRun> {
        let mut due = Vec::new();
        let bj = beijing_time(now_unix);
        let today = bj.format("%Y-%m-%d").to_string();
        let now_hm = (bj.hour(), bj.minute());

        for vc in &config.virtual_channels {
            if !vc.session.enabled {
                continue;
            }
            match &vc.trigger {
                TriggerConfig::Daily { time } => {
                    let Some(target_hm) = parse_hhmm(time) else {
                        continue;
                    };
                    let already_ran = self
                        .state
                        .channels
                        .get(&vc.id)
                        .is_some_and(|s| s.last_run_date == today);
                    if !already_ran && now_hm >= target_hm {
                        self.state
                            .channels
                            .entry(vc.id.clone())
                            .or_default()
                            .last_run_date = today.clone();
                        let _ = self.state.save(&self.state_dir);
                        due.push(DueVirtualRun {
                            id: vc.id.clone(),
                            trigger_kind: "daily",
                            prompt: build_virtual_prompt(
                                vc,
                                &format!("每日定时任务（{time}）"),
                                &[],
                                now_unix,
                            ),
                        });
                    }
                }
                TriggerConfig::Health {
                    interval_minutes,
                    cooldown_minutes,
                } => {
                    let interval = (*interval_minutes as u64).max(1) * 60;
                    let cooldown = (*cooldown_minutes as u64) * 60;
                    if !anomalies.is_empty() {
                        let last_alert = self.last_health_alert.get(&vc.id).copied();
                        let cooled = last_alert
                            .is_none_or(|prev| now_unix.saturating_sub(prev) >= cooldown);
                        if cooled {
                            self.last_health_alert.insert(vc.id.clone(), now_unix);
                            self.last_health_check.insert(vc.id.clone(), now_unix);
                            due.push(DueVirtualRun {
                                id: vc.id.clone(),
                                trigger_kind: "health_anomaly",
                                prompt: build_virtual_prompt(
                                    vc,
                                    "检测到运行异常",
                                    anomalies,
                                    now_unix,
                                ),
                            });
                            continue;
                        }
                    }
                    let last_check = *self.last_health_check.entry(vc.id.clone()).or_insert(now_unix);
                    if now_unix.saturating_sub(last_check) >= interval {
                        self.last_health_check.insert(vc.id.clone(), now_unix);
                        due.push(DueVirtualRun {
                            id: vc.id.clone(),
                            trigger_kind: "health_periodic",
                            prompt: build_virtual_prompt(
                                vc,
                                &format!("定时健康巡检（每 {interval_minutes} 分钟）"),
                                anomalies,
                                now_unix,
                            ),
                        });
                    }
                }
                TriggerConfig::Manual => {}
            }
        }
        due
    }

    pub fn record_result(
        &mut self,
        id: &str,
        now_unix: u64,
        status: &str,
        summary: &str,
        deliveries: usize,
    ) -> Result<()> {
        let bj = beijing_time(now_unix);
        let entry = self.state.channels.entry(id.to_owned()).or_default();
        entry.last_run_at = bj.format("%Y-%m-%d %H:%M:%S").to_string();
        if entry.last_run_date.is_empty() || status != "error" {
            entry.last_run_date = bj.format("%Y-%m-%d").to_string();
        }
        entry.last_status = status.to_owned();
        entry.last_summary = summary.chars().take(120).collect();
        entry.delivery_count = deliveries;
        self.state.save(&self.state_dir)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::SessionConfig;

    fn unix_bj(y: i32, m: u32, d: u32, h: u32, min: u32) -> u64 {
        let tz = FixedOffset::east_opt(8 * 3600).unwrap();
        chrono::NaiveDate::from_ymd_opt(y, m, d)
            .unwrap()
            .and_hms_opt(h, min, 0)
            .unwrap()
            .and_local_timezone(tz)
            .unwrap()
            .timestamp() as u64
    }

    #[test]
    fn daily_trigger_fires_once_per_beijing_day_and_survives_restart() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let cfg = Config {
            virtual_channels: vec![VirtualChannel {
                id: VIRTUAL_BRIEFING.into(),
                name: "每日简报".into(),
                icon: "📊".into(),
                cc_to: "ilink:a:peer".into(),
                trigger: TriggerConfig::Daily {
                    time: "21:00".into(),
                },
                session: SessionConfig {
                    enabled: true,
                    ..Default::default()
                },
            }],
            ..Default::default()
        };

        let mut sched = Scheduler::load(dir.path())?;
        assert!(sched.poll_due(&cfg, unix_bj(2026, 12, 25, 20, 59), &[]).is_empty());
        let runs = sched.poll_due(&cfg, unix_bj(2026, 12, 25, 21, 0), &[]);
        assert_eq!(runs.len(), 1);
        assert_eq!(runs[0].id, VIRTUAL_BRIEFING);
        // Same day later: must not duplicate.
        assert!(sched.poll_due(&cfg, unix_bj(2026, 12, 25, 21, 5), &[]).is_empty());
        // Fresh scheduler after restart: persisted last_run_date prevents duplicate.
        let mut reloaded = Scheduler::load(dir.path())?;
        assert!(reloaded.poll_due(&cfg, unix_bj(2026, 12, 25, 22, 0), &[]).is_empty());
        // Next day at 21:00 fires again.
        let next_day = reloaded.poll_due(&cfg, unix_bj(2026, 12, 26, 21, 0), &[]);
        assert_eq!(next_day.len(), 1);
        Ok(())
    }

    #[test]
    fn health_trigger_respects_interval_and_anomaly_cooldown() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let cfg = Config {
            virtual_channels: vec![VirtualChannel {
                id: VIRTUAL_SELF_OPS.into(),
                name: "Bridge 自我运维".into(),
                icon: "🛠️".into(),
                cc_to: "ilink:a:peer".into(),
                trigger: TriggerConfig::Health {
                    interval_minutes: 30,
                    cooldown_minutes: 15,
                },
                session: SessionConfig {
                    enabled: true,
                    ..Default::default()
                },
            }],
            ..Default::default()
        };

        let mut sched = Scheduler::load(dir.path())?;
        let t0 = 1_766_600_000;
        // First tick with no anomalies initializes check clock without spamming.
        assert!(sched.poll_due(&cfg, t0, &[]).is_empty());
        // Anomaly triggers immediately and obeys cooldown.
        let alert1 = sched.poll_due(&cfg, t0 + 60, &["个人微信接入停止".into()]);
        assert_eq!(alert1.len(), 1);
        assert_eq!(alert1[0].trigger_kind, "health_anomaly");
        assert!(sched
            .poll_due(&cfg, t0 + 600, &["个人微信接入停止".into()])
            .is_empty());
        let alert2 = sched.poll_due(&cfg, t0 + 60 + 15 * 60, &["个人微信接入停止".into()]);
        assert_eq!(alert2.len(), 1);
        // Periodic check after 30 minutes with no anomalies.
        assert!(sched.poll_due(&cfg, t0 + 60 + 15 * 60 + 29 * 60, &[]).is_empty());
        let periodic = sched.poll_due(&cfg, t0 + 60 + 15 * 60 + 30 * 60, &[]);
        assert_eq!(periodic.len(), 1);
        assert_eq!(periodic[0].trigger_kind, "health_periodic");
        Ok(())
    }

    #[test]
    fn control_queue_enqueues_and_drains_in_order() -> Result<()> {
        let dir = tempfile::tempdir()?;
        enqueue_control(
            dir.path(),
            &ControlRequest::TriggerVirtual {
                id: VIRTUAL_BRIEFING.into(),
                reason: "手动测试".into(),
            },
        )?;
        enqueue_control(
            dir.path(),
            &ControlRequest::ResetSession {
                id: VIRTUAL_BRIEFING.into(),
            },
        )?;
        let reqs = drain_controls(dir.path());
        assert_eq!(reqs.len(), 2);
        assert!(matches!(reqs[0], ControlRequest::TriggerVirtual { .. }));
        assert!(matches!(reqs[1], ControlRequest::ResetSession { .. }));
        assert!(drain_controls(dir.path()).is_empty());
        Ok(())
    }
}
