//! Bridge 2.0 configuration:
//! - Shared bots (`wechat`, `wecom`) for 1-to-many platforms
//! - `contacts` owning exclusive `channels` (including 1-to-1 paired iLink channels)
//! - System `virtual_channels` (e.g. daily briefing, self-ops), `roles`, and `templates`.
use crate::model::{
    Channel, Contact, InputTarget, ModelTiers, PendingChannel, Platform, Roles, Route,
    TriggerConfig, VirtualChannel, WeChatConfig, WeComConfig,
};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::{Path, PathBuf},
};

fn default_state_dir() -> PathBuf {
    "relay-data".into()
}
fn default_working_directory() -> PathBuf {
    "agent-workspace".into()
}
fn default_backend() -> String {
    "codex".into()
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Config {
    #[serde(default = "default_state_dir")]
    pub state_dir: PathBuf,
    #[serde(default = "default_working_directory")]
    pub working_directory: PathBuf,
    #[serde(default = "default_backend")]
    pub backend: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub model: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub default_tier: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub reasoning_effort: String,
    #[serde(default, skip_serializing_if = "ModelTiers::is_empty")]
    pub model_tiers: ModelTiers,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub codex_project_id: String,
    #[serde(default, skip_serializing_if = "Roles::is_empty")]
    pub roles: Roles,
    #[serde(default, skip_serializing_if = "WeChatConfig::is_default")]
    pub wechat: WeChatConfig,
    #[serde(default, skip_serializing_if = "WeComConfig::is_default")]
    pub wecom: WeComConfig,
    #[serde(default)]
    pub contacts: Vec<Contact>,
    #[serde(default = "VirtualChannel::defaults")]
    pub virtual_channels: Vec<VirtualChannel>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub pending_channels: Vec<PendingChannel>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub templates: BTreeMap<String, String>,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            state_dir: default_state_dir(),
            working_directory: default_working_directory(),
            backend: default_backend(),
            model: String::new(),
            default_tier: String::new(),
            reasoning_effort: String::new(),
            model_tiers: ModelTiers::default(),
            codex_project_id: String::new(),
            roles: Roles::default(),
            wechat: WeChatConfig::default(),
            wecom: WeComConfig::default(),
            contacts: Vec::new(),
            virtual_channels: VirtualChannel::defaults(),
            pending_channels: Vec::new(),
            templates: BTreeMap::new(),
        }
    }
}

impl Config {
    pub fn backend_name(&self) -> &'static str {
        if self.backend == "codex" {
            "Codex"
        } else {
            "OpenCode"
        }
    }

    /// Resolve the effective `(model, reasoning_effort)` for a session's chosen tier
    /// (`flash` / `medium` / `ultra`), falling back to `default_tier`, then global defaults.
    pub fn resolve_model<'a>(&'a self, tier: Option<&str>) -> (&'a str, &'a str) {
        let active_tier = tier
            .and_then(ModelTiers::normalize_tier)
            .or_else(|| ModelTiers::normalize_tier(&self.default_tier));
        if let Some(preset) = active_tier.and_then(|t| self.model_tiers.get(t)) {
            let model = if preset.model.is_empty() {
                self.model.as_str()
            } else {
                preset.model.as_str()
            };
            let effort = if preset.reasoning_effort.is_empty() {
                self.reasoning_effort.as_str()
            } else {
                preset.reasoning_effort.as_str()
            };
            return (model, effort);
        }
        (self.model.as_str(), self.reasoning_effort.as_str())
    }

    /// A standalone template file replaces `templates` and optional `role.*` in memory.
    pub fn load_with_templates(path: impl AsRef<Path>, templates: Option<&Path>) -> Result<Self> {
        let mut cfg = Self::load(path)?;
        if let Some(file) = templates {
            let text = fs::read_to_string(file).context("无法读取模板文件")?;
            cfg.templates = serde_yaml_ng::from_str(&text).context("模板 YAML 格式错误")?;
            let role_keys: Vec<String> = cfg
                .templates
                .keys()
                .filter(|k| Roles::is_valid_role_key(k))
                .cloned()
                .collect();
            for key in role_keys {
                if let Some(text) = cfg.templates.remove(&key) {
                    cfg.roles.set(&key, text);
                }
            }
        }
        Ok(cfg)
    }

    pub fn load(path: impl AsRef<Path>) -> Result<Self> {
        let path = std::path::absolute(path)?;
        let text = fs::read_to_string(&path).context("无法读取配置文件")?;
        Self::parse(&text, path.parent().context("无配置目录")?)
    }

    /// Parse and validate while keeping relative paths untouched (used by panel editing).
    pub fn parse_raw(text: &str) -> Result<Self> {
        let mut config: Self = serde_yaml_ng::from_str(text).context("配置 YAML 格式错误")?;
        config.prepare_and_validate()?;
        Ok(config)
    }

    pub fn parse(text: &str, dir: &Path) -> Result<Self> {
        let mut config = Self::parse_raw(text)?;
        config.resolve_paths(dir);
        Ok(config)
    }

    pub fn resolve_paths(&mut self, dir: &Path) {
        self.working_directory = dir.join(&self.working_directory);
        self.state_dir = dir.join(&self.state_dir);
    }

    pub fn prepare_and_validate(&mut self) -> Result<()> {
        ensure!(
            matches!(self.backend.as_str(), "codex" | "opencode"),
            "模型后端须为 codex 或 opencode"
        );
        ensure!(
            matches!(self.default_tier.as_str(), "" | "flash" | "medium" | "ultra"),
            "默认模型档位须为空或 flash / medium / ultra"
        );
        for effort in [
            self.reasoning_effort.as_str(),
            self.model_tiers.flash.reasoning_effort.as_str(),
            self.model_tiers.medium.reasoning_effort.as_str(),
            self.model_tiers.ultra.reasoning_effort.as_str(),
        ] {
            ensure!(
                matches!(
                    effort,
                    "" | "low" | "medium" | "high" | "xhigh" | "max" | "ultra" | "persistent"
                ),
                "推理强度须为空或 low / medium / high / xhigh / max / ultra / persistent"
            );
        }
        ensure!(
            !self.wechat.group_prefix.is_empty()
                && !self.wechat.group_prefix.contains(char::is_whitespace),
            "群聊触发前缀不能为空或包含空白"
        );
        for slug in self.roles.custom.keys() {
            ensure!(
                Roles::is_valid_slug(slug) && !Roles::is_builtin(slug),
                "自定义角色标识须为小写字母、数字或下划线 · {slug}"
            );
        }

        let mut contact_ids = BTreeSet::new();
        let mut channel_ids = BTreeSet::new();
        let mut ilink_accounts = BTreeSet::new();
        for contact in &mut self.contacts {
            ensure!(
                !contact.id.is_empty() && !contact.id.contains(char::is_whitespace),
                "联系人 ID 不能为空或包含空白"
            );
            ensure!(
                contact_ids.insert(contact.id.clone()),
                "联系人 ID 重复 · {}",
                contact.id
            );
            ensure!(
                !contact.name.trim().is_empty() && !contact.name.contains(['\r', '\n']),
                "联系人名称须为单行非空文本"
            );
            let is_group = contact.is_group();
            for ch in &mut contact.channels {
                ensure!(
                    !ch.id.is_empty() && !ch.id.contains(char::is_whitespace),
                    "渠道 ID 不能为空或包含空白"
                );
                ensure!(!ch.id.starts_with("virtual:"), "virtual: 前缀保留给系统虚拟会话");
                ensure!(
                    channel_ids.insert(ch.id.clone()),
                    "渠道 ID 重复 · {}",
                    ch.id
                );
                match ch.platform {
                    Platform::ILink => {
                        ensure!(!is_group, "iLink 仅支持个人私聊 · {}", ch.id);
                        let (account, peer) = ch
                            .id
                            .strip_prefix("ilink:")
                            .and_then(|s| s.split_once(':'))
                            .context("iLink 渠道 ID 格式应为 ilink:<account>:<peer>")?;
                        ensure!(
                            !account.is_empty()
                                && account.len() <= 64
                                && account
                                    .bytes()
                                    .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
                                && !peer.is_empty(),
                            "iLink 渠道 ID 格式无效 · {}",
                            ch.id
                        );
                        ensure!(
                            ilink_accounts.insert(account.to_owned()),
                            "同一 iLink 账号仅支持一对一私聊 · {account}"
                        );
                    }
                    Platform::WeCom => {
                        if is_group {
                            let chat = ch
                                .id
                                .strip_prefix("wecom:group:")
                                .context("企微群渠道 ID 应以 wecom:group: 开头")?;
                            ensure!(
                                !chat.is_empty() && !chat.contains(':'),
                                "企微群 ID 格式错误"
                            );
                        } else {
                            let peer = ch
                                .id
                                .strip_prefix("wecom:")
                                .filter(|s| !s.starts_with("group:"))
                                .context("企微私聊渠道 ID 应为 wecom:<userid>")?;
                            ensure!(
                                !peer.is_empty() && !peer.contains(':'),
                                "企微私聊 ID 格式错误"
                            );
                        }
                    }
                    Platform::WeChat => {
                        ensure!(
                            self.wechat.is_configured(),
                            "存在个人微信渠道但未配置 wechat.account"
                        );
                        if is_group {
                            ensure!(
                                ch.id.ends_with("@chatroom"),
                                "个人微信群渠道 ID 应以 @chatroom 结尾 · {}",
                                ch.id
                            );
                        } else {
                            ensure!(
                                !ch.id.ends_with("@chatroom") && !ch.id.contains(':'),
                                "个人微信私聊渠道 ID 格式错误 · {}",
                                ch.id
                            );
                        }
                    }
                }
                if !ch.prefix.is_empty() {
                    ensure!(
                        !ch.prefix.contains(char::is_whitespace),
                        "群聊触发前缀不能包含空白"
                    );
                }
            }
        }

        for default_vc in VirtualChannel::defaults() {
            if !self.virtual_channels.iter().any(|v| v.id == default_vc.id) {
                self.virtual_channels.push(default_vc);
            }
        }
        let mut virtual_ids = BTreeSet::new();
        for vc in &self.virtual_channels {
            ensure!(
                vc.id.starts_with("virtual:") && !vc.id.contains(char::is_whitespace),
                "虚拟会话 ID 须以 virtual: 开头且不含空白 · {}",
                vc.id
            );
            ensure!(
                virtual_ids.insert(vc.id.clone()),
                "虚拟会话 ID 重复 · {}",
                vc.id
            );
            ensure!(
                !vc.name.trim().is_empty() && !vc.name.contains(['\r', '\n']),
                "虚拟会话名称须为单行非空文本"
            );
            ensure!(
                !vc.icon.contains(['\r', '\n']),
                "虚拟会话图标不能包含换行"
            );
            match &vc.trigger {
                TriggerConfig::Daily { time } if !time.trim().is_empty() => {
                    let valid = time
                        .split_once(':')
                        .and_then(|(h, m)| {
                            (h.len() == 2 && m.len() == 2)
                                .then(|| (h.parse::<u32>().ok(), m.parse::<u32>().ok()))
                        })
                        .is_some_and(|(h, m)| {
                            h.is_some_and(|h| h < 24) && m.is_some_and(|m| m < 60)
                        });
                    ensure!(valid, "每日执行时间须为 HH:MM（如 21:00）· {time}");
                }
                TriggerConfig::Health {
                    interval_minutes,
                    cooldown_minutes,
                } => {
                    ensure!(*interval_minutes > 0, "巡检间隔须大于 0 分钟");
                    ensure!(*cooldown_minutes > 0, "冷却时间须大于 0 分钟");
                }
                _ => {}
            }
        }

        self.validate_routes()?;
        Ok(())
    }

    fn validate_routes(&self) -> Result<()> {
        let is_writable = |id: &str| {
            self.channel(id)
                .is_some_and(|(_, ch)| !ch.platform.is_read_only())
        };

        for target in [&self.wechat.group_reply_to, &self.wechat.group_notice_to] {
            ensure!(
                target.is_empty() || is_writable(target),
                "默认消息出口尚未接入或为只读"
            );
        }
        if self.wechat.discover_groups {
            ensure!(
                !self.wechat.group_notice_to.is_empty() && !self.wechat.group_reply_to.is_empty(),
                "发现新群时须指定通知和回复出口"
            );
        }

        for contact in &self.contacts {
            for ch in &contact.channels {
                if !ch.merge_into.is_empty() {
                    ensure!(
                        ch.platform.can_merge(contact.is_group()),
                        "只有个人微信私聊可指定资料并入目标"
                    );
                    let target = contact
                        .channel(&ch.merge_into)
                        .context("资料并入目标须为同一联系人的渠道")?;
                    ensure!(
                        target.platform.accepts_materials(),
                        "个微Bot私聊须选择本人的 iLink 聊天"
                    );
                }
                if !ch.reply_to.is_empty() {
                    ensure!(is_writable(&ch.reply_to), "回复目标须为已接入的可发送渠道");
                    if !contact.is_group() {
                        ensure!(
                            contact.channel(&ch.reply_to).is_some(),
                            "私聊回复须选择同一联系人的渠道"
                        );
                    }
                }
                if contact.is_group() && ch.platform.is_read_only() {
                    let target = ch.resolve_reply_target(contact, self, None, false);
                    ensure!(
                        target.is_some_and(is_writable),
                        "个人微信群须指定可用的回复出口"
                    );
                }
            }
        }

        for vc in &self.virtual_channels {
            if !vc.cc_to.is_empty() {
                ensure!(
                    is_writable(&vc.cc_to),
                    "{} 的抄送目标须为已接入的可发送渠道",
                    vc.name
                );
            }
        }
        Ok(())
    }

    /// Account scope identifier used to validate state files (WeChat account if configured).
    pub fn state_account(&self) -> &str {
        if self.wechat.is_configured() {
            self.wechat.account.as_str()
        } else {
            "bridge"
        }
    }

    /// All configured 1-to-1 iLink account IDs (extracted from `ilink:<account>:<peer>` channels).
    pub fn ilink_accounts(&self) -> impl Iterator<Item = &str> {
        self.all_channels().filter_map(|(_, ch)| ch.ilink_account())
    }

    pub fn has_ilink_account(&self, account: &str) -> bool {
        self.ilink_accounts().any(|a| a == account)
    }

    pub fn contact(&self, id: &str) -> Option<&Contact> {
        self.contacts.iter().find(|c| c.id == id)
    }

    pub fn contact_mut(&mut self, id: &str) -> Option<&mut Contact> {
        self.contacts.iter_mut().find(|c| c.id == id)
    }

    pub fn channel(&self, channel_id: &str) -> Option<(&Contact, &Channel)> {
        self.contacts
            .iter()
            .find_map(|contact| contact.channel(channel_id).map(|ch| (contact, ch)))
    }

    pub fn channel_mut(&mut self, channel_id: &str) -> Option<&mut Channel> {
        self.contacts
            .iter_mut()
            .find_map(|contact| contact.channel_mut(channel_id))
    }

    pub fn route(&self, channel_id: &str, sender_id: &str, explicit: bool) -> Result<Route> {
        let (contact, channel) = self.channel(channel_id).context("消息入口未登记")?;
        Ok(channel.route(contact, self, sender_id, explicit))
    }

    pub fn all_channels(&self) -> impl Iterator<Item = (&Contact, &Channel)> {
        self.contacts
            .iter()
            .flat_map(|contact| contact.channels.iter().map(move |ch| (contact, ch)))
    }

    pub fn owns_session(&self, contact: &Contact, channel: &Channel) -> bool {
        matches!(
            channel.input_target(contact, self),
            InputTarget::OwnSession(_)
        )
    }

    pub fn material_sources_for(&self, channel_id: &str) -> Vec<String> {
        self.all_channels()
            .filter(|(contact, ch)| {
                matches!(
                    ch.input_target(contact, self),
                    InputTarget::MergeInto(target) if target == channel_id
                )
            })
            .map(|(_, ch)| ch.id.clone())
            .collect()
    }

    pub fn virtual_channel(&self, id: &str) -> Option<&VirtualChannel> {
        self.virtual_channels.iter().find(|v| v.id == id)
    }

    pub fn virtual_channel_mut(&mut self, id: &str) -> Option<&mut VirtualChannel> {
        self.virtual_channels.iter_mut().find(|v| v.id == id)
    }

    pub fn virtual_cc_recipient_name(&self, vc: &VirtualChannel) -> Option<&str> {
        (!vc.cc_to.is_empty())
            .then(|| self.channel(&vc.cc_to).map(|(c, _)| c.name.as_str()))
            .flatten()
    }

    /// Contacts bound as personal material contributors for `channel_id` (even if merge is paused).
    pub fn bound_channels_for<'a>(
        &'a self,
        channel_id: &'a str,
    ) -> impl Iterator<Item = (&'a Contact, &'a Channel)> {
        self.all_channels()
            .filter(move |(_, ch)| ch.merge_into == channel_id && !ch.session.enabled)
    }
}
