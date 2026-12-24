//! Offline inspection. This reader never advances a cursor or consumes a QR welcome.
use crate::config::{BRIEFING, Config, SourceKind};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use serde_json::Value;
use std::{collections::BTreeMap, fs, io::ErrorKind, path::Path};

#[derive(Default)]
pub struct State {
    pub bindings: BTreeMap<String, String>,
    inactive: BTreeMap<String, String>,
    pub cursors: BTreeMap<String, String>,
    pub bot_ids: BTreeMap<String, String>,
}

#[derive(Deserialize)]
struct Bindings {
    account: String,
    backend: Option<String>,
    sessions: BTreeMap<String, String>,
}

#[derive(Deserialize)]
struct Cursor {
    bot_id: String,
    cursor: String,
}

#[derive(Deserialize)]
struct ReportState {
    session_id: Option<String>,
}

fn read<T: serde::de::DeserializeOwned>(path: &Path) -> Result<Option<T>> {
    match fs::read(path) {
        Ok(bytes) => {
            Ok(Some(serde_json::from_slice(&bytes).with_context(|| {
                format!("状态文件格式错误 · {}", path.display())
            })?))
        }
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e).with_context(|| format!("无法读取状态文件 · {}", path.display())),
    }
}

impl State {
    /// Keep removed and switched-off conversations on disk without opening them.
    pub(crate) fn all_bindings(&self) -> BTreeMap<&String, &String> {
        self.inactive.iter().chain(&self.bindings).collect()
    }

    pub fn load(config: &Config) -> Result<Self> {
        let mut state = Self::default();
        let dir = &config.state_dir;
        let saved = read::<Bindings>(&dir.join("sessions.json"))?;
        let mut same_backend = true;
        if let Some(saved) = saved {
            ensure!(saved.account == config.account, "状态目录属于其他微信账号");
            same_backend = saved.backend.as_deref().unwrap_or("codex") == config.backend;
            if same_backend {
                (state.bindings, state.inactive) =
                    saved.sessions.into_iter().partition(|(id, _)| {
                        config.source(id).is_some_and(|s| {
                            s.kind() != SourceKind::Briefing && config.owns_session(s)
                        })
                    });
            }
        }

        for source in &config.sources {
            if same_backend && config.owns_session(source) {
                if let Some(id) = &source.native_id {
                    state.bindings.insert(source.id.clone(), id.clone());
                }
                if source.kind() == SourceKind::Briefing
                    && let Some(id) = read::<ReportState>(&dir.join("briefings/state.json"))?
                        .and_then(|s| s.session_id)
                {
                    state.bindings.insert(BRIEFING.into(), id);
                }
            }
            let account = &source.ilink_account;
            if source.kind() == SourceKind::ILink && !state.cursors.contains_key(account) {
                let path = dir.join("ilink/accounts").join(account).join("cursor.json");
                if let Some(cursor) = read::<Cursor>(&path)? {
                    state.bot_ids.insert(account.clone(), cursor.bot_id);
                    state.cursors.insert(account.clone(), cursor.cursor);
                }
            }
        }
        Ok(state)
    }
}

/// Load only the configured account's quote cache, not its login data.
pub fn references(config: &Config, account: &str) -> Result<Value> {
    ensure!(
        !account.is_empty() && config.sources.iter().any(|s| s.ilink_account == account),
        "iLink 账号未登记"
    );
    let path = config
        .state_dir
        .join("ilink/accounts")
        .join(account)
        .join("references.json");
    Ok(read(&path)?.unwrap_or_else(|| Value::Object(Default::default())))
}
