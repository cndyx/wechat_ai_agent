//! Offline inspection. This reader never advances a cursor or consumes a QR welcome.
use crate::{config::Config, model::ModelTiers};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use serde_json::Value;
use std::{collections::BTreeMap, fs, io::ErrorKind, path::Path};

#[derive(Default)]
pub struct State {
    pub bindings: BTreeMap<String, String>,
    inactive: BTreeMap<String, String>,
    pub tiers: BTreeMap<String, String>,
    pub cursors: BTreeMap<String, String>,
    pub bot_ids: BTreeMap<String, String>,
}

#[derive(Deserialize)]
struct Bindings {
    #[serde(default)]
    account: String,
    backend: Option<String>,
    sessions: BTreeMap<String, String>,
    #[serde(default)]
    tiers: BTreeMap<String, String>,
}

#[derive(Deserialize)]
struct Cursor {
    bot_id: String,
    cursor: String,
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

    /// Re-partition existing bindings when channels or virtual channels are toggled via hot-reload.
    pub fn reconcile_config(&mut self, config: &Config) {
        let mut all = BTreeMap::new();
        all.extend(std::mem::take(&mut self.inactive));
        all.extend(std::mem::take(&mut self.bindings));
        for (contact, ch) in config.all_channels() {
            if config.owns_session(contact, ch)
                && let Some(id) = &ch.session.native_id
            {
                all.insert(ch.id.clone(), id.clone());
            }
        }
        for vc in &config.virtual_channels {
            if vc.session.enabled
                && let Some(id) = &vc.session.native_id
            {
                all.insert(vc.id.clone(), id.clone());
            }
        }
        (self.bindings, self.inactive) = all.into_iter().partition(|(id, _)| {
            config
                .channel(id)
                .is_some_and(|(contact, ch)| config.owns_session(contact, ch))
                || config
                    .virtual_channel(id)
                    .is_some_and(|vc| vc.session.enabled)
        });
    }

    pub fn load(config: &Config) -> Result<Self> {
        let mut state = Self::default();
        let dir = &config.state_dir;
        let saved = read::<Bindings>(&dir.join("sessions.json"))?;
        let mut same_backend = true;
        if let Some(saved) = saved {
            if config.wechat.is_configured() && !saved.account.is_empty() {
                ensure!(
                    saved.account == config.wechat.account,
                    "状态目录属于其他微信账号"
                );
            }
            same_backend = saved.backend.as_deref().unwrap_or("codex") == config.backend;
            for (id, tier) in saved.tiers {
                if let Some(normalized) = ModelTiers::normalize_tier(&tier) {
                    state.tiers.insert(id, normalized.to_owned());
                }
            }
            if same_backend {
                (state.bindings, state.inactive) =
                    saved.sessions.into_iter().partition(|(id, _)| {
                        config
                            .channel(id)
                            .is_some_and(|(contact, ch)| config.owns_session(contact, ch))
                            || config
                                .virtual_channel(id)
                                .is_some_and(|vc| vc.session.enabled)
                    });
            }
        }

        if same_backend {
            for (contact, ch) in config.all_channels() {
                if config.owns_session(contact, ch)
                    && let Some(id) = &ch.session.native_id
                {
                    state.bindings.insert(ch.id.clone(), id.clone());
                }
            }
            for vc in &config.virtual_channels {
                if vc.session.enabled
                    && let Some(id) = &vc.session.native_id
                {
                    state.bindings.insert(vc.id.clone(), id.clone());
                }
            }
        }

        for account in config.ilink_accounts() {
            if !state.cursors.contains_key(account) {
                let path = dir.join("ilink/accounts").join(account).join("cursor.json");
                if let Some(cursor) = read::<Cursor>(&path)? {
                    state.bot_ids.insert(account.to_owned(), cursor.bot_id);
                    state.cursors.insert(account.to_owned(), cursor.cursor);
                }
            }
        }
        Ok(state)
    }
}

/// Load only the configured iLink account's quote cache, not its login data.
pub fn references(config: &Config, account: &str) -> Result<Value> {
    ensure!(config.has_ilink_account(account), "iLink 账号未登记");
    let path = config
        .state_dir
        .join("ilink/accounts")
        .join(account)
        .join("references.json");
    Ok(read(&path)?.unwrap_or_else(|| Value::Object(Default::default())))
}
