//! Shared Bridge 2.0 domain model:
//! - Platform capability policy (`Platform`)
//! - Shared 1-to-many bots (`WeChatConfig`, `WeComConfig`) — iLink is 1-to-1 paired per channel
//! - Contacts (`Contact`) owning exclusive `Channel`s + built-in `VirtualChannel`s.
use crate::config::Config;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const VIRTUAL_BRIEFING: &str = "virtual:briefing";
pub const VIRTUAL_SELF_OPS: &str = "virtual:self-ops";
pub const DEFAULT_PRIVATE_BASE: &str = "<bridge.protocol>\n\n<session.info>\n\n<role.private>";
pub const DEFAULT_GROUP_BASE: &str = "<bridge.protocol>\n\n<session.info>\n\n<role.group>";
pub const DEFAULT_VIRTUAL_BASE: &str = "<bridge.protocol>\n\n<session.info>\n\n<role.general>";

/// Mapping target for one user-facing model tier (`flash` / `medium` / `ultra`).
/// Blank fields inherit the global default `model` / `reasoning_effort`.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct TierPreset {
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub model: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub reasoning_effort: String,
}

impl TierPreset {
    pub fn is_empty(&self) -> bool {
        self.model.is_empty() && self.reasoning_effort.is_empty()
    }
}

/// Three fixed self-service model tiers exposed to chat users via `/model`.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct ModelTiers {
    #[serde(default, skip_serializing_if = "TierPreset::is_empty")]
    pub flash: TierPreset,
    #[serde(default, skip_serializing_if = "TierPreset::is_empty")]
    pub medium: TierPreset,
    #[serde(default, skip_serializing_if = "TierPreset::is_empty")]
    pub ultra: TierPreset,
}

impl ModelTiers {
    pub const TIERS: [(&'static str, &'static str, &'static str); 3] = [
        ("flash", "Flash · 快速档", "/m快速 · /model flash · 响应最快，适合日常问答与轻量任务"),
        ("medium", "Medium · 均衡档", "/m均衡 · /model medium · 速度与深度兼顾，适合常规协作"),
        ("ultra", "Ultra · 深度档", "/m深度 · /model ultra · 最强推理能力，适合复杂分析与长任务"),
    ];

    pub fn is_empty(&self) -> bool {
        self.flash.is_empty() && self.medium.is_empty() && self.ultra.is_empty()
    }

    pub fn normalize_tier(raw: &str) -> Option<&'static str> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "flash" | "快速" | "极速" => Some("flash"),
            "medium" | "均衡" => Some("medium"),
            "ultra" | "深度" => Some("ultra"),
            _ => None,
        }
    }

    pub fn tier_label(tier: Option<&str>) -> &'static str {
        match tier.and_then(Self::normalize_tier) {
            Some("flash") => "flash（快速）",
            Some("medium") => "medium（均衡）",
            Some("ultra") => "ultra（深度）",
            _ => "默认",
        }
    }

    pub fn effective_tier_label(session_tier: Option<&str>, default_tier: &str) -> String {
        if let Some(t) = session_tier.and_then(Self::normalize_tier) {
            return Self::tier_label(Some(t)).to_owned();
        }
        if let Some(d) = Self::normalize_tier(default_tier) {
            return format!("默认 · {}", Self::tier_label(Some(d)));
        }
        "默认".to_owned()
    }

    pub fn get(&self, tier: &str) -> Option<&TierPreset> {
        match Self::normalize_tier(tier)? {
            "flash" => Some(&self.flash),
            "medium" => Some(&self.medium),
            "ultra" => Some(&self.ultra),
            _ => None,
        }
    }

    pub fn get_mut(&mut self, tier: &str) -> Option<&mut TierPreset> {
        match Self::normalize_tier(tier)? {
            "flash" => Some(&mut self.flash),
            "medium" => Some(&mut self.medium),
            "ultra" => Some(&mut self.ultra),
            _ => None,
        }
    }
}

fn default_true() -> bool {
    true
}

fn default_prefix() -> String {
    "/ai".into()
}

/// Platform capability policy shared across all channels on that platform.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Platform {
    #[default]
    #[serde(rename = "ilink")]
    ILink,
    #[serde(rename = "wechat")]
    WeChat,
    #[serde(rename = "wecom")]
    WeCom,
}

impl Platform {
    pub fn name(self) -> &'static str {
        match self {
            Self::ILink => "iLink",
            Self::WeChat => "个人微信",
            Self::WeCom => "企业微信",
        }
    }

    pub fn chat_name(self, is_group: bool) -> &'static str {
        match self {
            Self::ILink => "iLink 聊天",
            Self::WeChat if is_group => "个微Bot群聊",
            Self::WeChat => "个微Bot私聊",
            Self::WeCom if is_group => "企微Bot群聊",
            Self::WeCom => "企微Bot私聊",
        }
    }

    pub fn is_read_only(self) -> bool {
        self == Self::WeChat
    }

    pub fn access_mode(self) -> &'static str {
        if self.is_read_only() { "只读" } else { "收发" }
    }

    pub fn can_merge(self, is_group: bool) -> bool {
        !is_group && self == Self::WeChat
    }

    pub fn accepts_materials(self) -> bool {
        self == Self::ILink
    }

    /// Per-message UTF-8 byte ceiling for outbound text chunks.
    pub fn max_text_bytes(self) -> usize {
        match self {
            Self::WeCom => 1800,
            Self::ILink | Self::WeChat => 6000,
        }
    }

    pub fn merge_hint(self) -> &'static str {
        match self {
            Self::WeChat => {
                "收到的资料随目标渠道的下一条请求一起提交。这可以补足 iLink 不能接收转发消息的限制。"
            }
            _ => "收到的资料随目标渠道的下一条请求一起提交。",
        }
    }
}

/// Global shared personal WeChat Bot (one local WeChat desktop account serving all WeChat channels).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct WeChatConfig {
    /// Local WeChat account directory name (e.g. `wxid_xxxx`).
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub account: String,
    /// Display name used by `<wechat_bot.name>` and `<bot.name>`.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub name: String,
    /// Optional contact QR image path relative to `state_dir` (`<wechat_bot.qr>`).
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub qr_image: String,
    #[serde(default = "default_prefix")]
    pub group_prefix: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub group_reply_to: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub group_notice_to: String,
    #[serde(default)]
    pub discover_groups: bool,
    #[serde(default)]
    pub prefer_group_sender: bool,
}

impl Default for WeChatConfig {
    fn default() -> Self {
        Self {
            account: String::new(),
            name: String::new(),
            qr_image: String::new(),
            group_prefix: default_prefix(),
            group_reply_to: String::new(),
            group_notice_to: String::new(),
            discover_groups: false,
            prefer_group_sender: false,
        }
    }
}

impl WeChatConfig {
    pub fn is_configured(&self) -> bool {
        !self.account.trim().is_empty()
    }

    pub fn display_name(&self) -> Option<&str> {
        (!self.name.trim().is_empty()).then_some(self.name.as_str())
    }

    pub fn is_default(&self) -> bool {
        *self == Self::default()
    }
}

/// Global shared WeCom Bot serving all enterprise WeChat private and group channels.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct WeComConfig {
    /// Display name used by `<bot.name>`.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub name: String,
}

impl WeComConfig {
    pub fn display_name(&self) -> Option<&str> {
        (!self.name.trim().is_empty()).then_some(self.name.as_str())
    }

    pub fn is_default(&self) -> bool {
        *self == Self::default()
    }
}

/// Built-in and user-defined preset role instructions referenced directly via
/// `<role.private>`, `<role.group>`, `<role.general>`, or `<role.<custom>>`
/// inside a session's `base_instructions`.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct Roles {
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub private: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub group: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub general: String,
    #[serde(flatten, default, skip_serializing_if = "BTreeMap::is_empty")]
    pub custom: BTreeMap<String, String>,
}

impl Roles {
    pub const ENTRIES: [(&'static str, &'static str); 3] = [
        ("工作私聊", "role.private"),
        ("工作群聊", "role.group"),
        ("通用助手", "role.general"),
    ];

    pub fn is_valid_slug(slug: &str) -> bool {
        let mut bytes = slug.bytes();
        let Some(first) = bytes.next() else {
            return false;
        };
        first.is_ascii_lowercase()
            && slug.len() <= 48
            && bytes.all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
    }

    pub fn is_valid_role_key(key: &str) -> bool {
        key.strip_prefix("role.").is_some_and(Self::is_valid_slug)
    }

    pub fn is_builtin(key: &str) -> bool {
        matches!(
            key,
            "role.private" | "private" | "role.group" | "group" | "role.general" | "general"
        )
    }

    pub fn all_entries(&self) -> Vec<(String, String)> {
        let mut out: Vec<(String, String)> = Self::ENTRIES
            .iter()
            .map(|(title, key)| ((*title).to_owned(), (*key).to_owned()))
            .collect();
        for slug in self.custom.keys() {
            out.push((slug.clone(), format!("role.{slug}")));
        }
        out
    }

    pub fn is_empty(&self) -> bool {
        self.private.is_empty()
            && self.group.is_empty()
            && self.general.is_empty()
            && self.custom.is_empty()
    }

    pub fn get(&self, key: &str) -> Option<&str> {
        match key {
            "role.private" | "private" => Some(&self.private),
            "role.group" | "group" => Some(&self.group),
            "role.general" | "general" => Some(&self.general),
            _ => {
                let slug = key.strip_prefix("role.").unwrap_or(key);
                self.custom.get(slug).map(String::as_str)
            }
        }
    }

    pub fn get_mut(&mut self, key: &str) -> Option<&mut String> {
        match key {
            "role.private" | "private" => Some(&mut self.private),
            "role.group" | "group" => Some(&mut self.group),
            "role.general" | "general" => Some(&mut self.general),
            _ => {
                let slug = key.strip_prefix("role.").unwrap_or(key);
                self.custom.get_mut(slug)
            }
        }
    }

    pub fn set(&mut self, key: &str, value: String) {
        match key {
            "role.private" | "private" => self.private = value,
            "role.group" | "group" => self.group = value,
            "role.general" | "general" => self.general = value,
            _ => {
                let slug = key.strip_prefix("role.").unwrap_or(key);
                if Self::is_valid_slug(slug) {
                    self.custom.insert(slug.to_owned(), value);
                }
            }
        }
    }

    pub fn remove_custom(&mut self, key: &str) -> bool {
        if Self::is_builtin(key) {
            return false;
        }
        let slug = key.strip_prefix("role.").unwrap_or(key);
        self.custom.remove(slug).is_some()
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ContactKind {
    #[default]
    Person,
    Group,
}

/// Independent model session configuration owned by a channel or scheduled briefing.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct SessionConfig {
    #[serde(default = "default_true")]
    pub enabled: bool,
    /// Direct base instructions template for new conversations.
    /// Leave blank to use the default composition for private / group / briefing.
    /// May reference `<bridge.protocol>`, `<session.info>`, `<role.private>`,
    /// `<role.group>`, and `<role.general>`.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub base_instructions: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub native_id: Option<String>,
}

impl Default for SessionConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            base_instructions: String::new(),
            native_id: None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SessionKind {
    Private,
    Group,
    Virtual,
}

impl SessionConfig {
    pub fn default_base(kind: SessionKind) -> &'static str {
        match kind {
            SessionKind::Private => DEFAULT_PRIVATE_BASE,
            SessionKind::Group => DEFAULT_GROUP_BASE,
            SessionKind::Virtual => DEFAULT_VIRTUAL_BASE,
        }
    }

    pub fn effective_pattern(&self, kind: SessionKind) -> &str {
        if self.base_instructions.trim().is_empty() {
            Self::default_base(kind)
        } else {
            &self.base_instructions
        }
    }

    /// Concise summary of which preset roles this session references (for `/status` and search).
    pub fn role_summary(&self, kind: SessionKind) -> String {
        let pattern = self.effective_pattern(kind);
        let mut names = Vec::new();
        for (token, label) in [
            ("<role.private>", "工作私聊"),
            ("<role.group>", "工作群聊"),
            ("<role.general>", "通用助手"),
        ] {
            if pattern.contains(token) {
                names.push(label);
            }
        }
        if names.is_empty() {
            "自定义".into()
        } else {
            names.join("、")
        }
    }
}

/// Where an incoming message on a channel should be routed.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum InputTarget<'a> {
    OwnSession(&'a str),
    MergeInto(&'a str),
    Ignore,
}

/// Resolved session owner and outbound reply destination for an inbound event.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Route {
    /// Owning channel_id (empty if this channel ignores chat input).
    pub session_id: String,
    /// Outbound reply channel_id (empty for material-only or ignored channels).
    pub reply_to: String,
    pub platform: Platform,
    pub is_group: bool,
}

/// One concrete chat channel owned exclusively by a single Contact.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Channel {
    pub id: String,
    pub platform: Platform,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub prefix: String,
    #[serde(default)]
    pub session: SessionConfig,
    #[serde(default)]
    pub merge_enabled: bool,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub merge_into: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub reply_to: String,
    #[serde(default = "default_true")]
    pub notifications: bool,
}

impl Default for Channel {
    fn default() -> Self {
        Self {
            id: String::new(),
            platform: Platform::ILink,
            prefix: String::new(),
            session: SessionConfig::default(),
            merge_enabled: false,
            merge_into: String::new(),
            reply_to: String::new(),
            notifications: true,
        }
    }
}

impl Channel {
    pub fn pending(platform: Platform, merge_into: String) -> Self {
        let merge = platform.can_merge(false);
        Self {
            id: String::new(),
            platform,
            prefix: String::new(),
            session: SessionConfig {
                enabled: !merge,
                ..SessionConfig::default()
            },
            merge_enabled: merge,
            merge_into,
            reply_to: String::new(),
            notifications: !platform.is_read_only(),
        }
    }

    /// Account directory ID for a 1-to-1 paired iLink channel (`ilink:<account>:<peer>`).
    pub fn ilink_account(&self) -> Option<&str> {
        if self.platform != Platform::ILink {
            return None;
        }
        self.id
            .strip_prefix("ilink:")
            .and_then(|s| s.split_once(':'))
            .map(|(account, _)| account)
    }

    /// Display name of the shared bot serving this channel (`None` for 1-to-1 iLink).
    pub fn shared_bot_name<'a>(&self, cfg: &'a Config) -> Option<&'a str> {
        match self.platform {
            Platform::WeChat => cfg.wechat.display_name(),
            Platform::WeCom => cfg.wecom.display_name(),
            Platform::ILink => None,
        }
    }

    pub fn effective_prefix<'a>(&'a self, cfg: &'a Config) -> &'a str {
        if self.prefix.is_empty() {
            &cfg.wechat.group_prefix
        } else {
            &self.prefix
        }
    }

    pub fn allows_notifications(&self) -> bool {
        !self.platform.is_read_only() && self.notifications
    }

    pub fn show_merge(&self, is_group: bool) -> bool {
        !self.session.enabled && self.platform.can_merge(is_group)
    }

    pub fn merges_materials(&self, contact: &Contact) -> bool {
        !contact.is_group()
            && self.platform.can_merge(false)
            && !self.session.enabled
            && self.merge_enabled
            && !self.merge_into.is_empty()
    }

    pub fn input_target<'a>(&'a self, contact: &'a Contact, cfg: &'a Config) -> InputTarget<'a> {
        if self.session.enabled {
            if !contact.is_group()
                && self.platform.is_read_only()
                && self.resolve_reply_target(contact, cfg, None, false).is_none()
            {
                return InputTarget::Ignore;
            }
            return InputTarget::OwnSession(&self.id);
        }
        if self.merges_materials(contact)
            && contact
                .channel(&self.merge_into)
                .is_some_and(|target| target.session.enabled)
        {
            return InputTarget::MergeInto(&self.merge_into);
        }
        InputTarget::Ignore
    }

    /// Resolve the outbound reply destination for a request initiated on this channel.
    /// Changing the reply destination never moves the model session.
    pub fn resolve_reply_target<'a>(
        &'a self,
        contact: &'a Contact,
        cfg: &'a Config,
        sender_channel_id: Option<&str>,
        explicit: bool,
    ) -> Option<&'a str> {
        if contact.is_group() {
            if explicit
                && cfg.wechat.prefer_group_sender
                && let Some(sender_id) = sender_channel_id
                && let Some((sender_contact, _)) = cfg.channel(sender_id)
                && let Some(outlet) = sender_contact.default_writable_channel()
            {
                return Some(&outlet.id);
            }
            if !self.reply_to.is_empty() {
                return Some(&self.reply_to);
            }
            if !self.platform.is_read_only() {
                return Some(&self.id);
            }
            return (!cfg.wechat.group_reply_to.is_empty())
                .then_some(cfg.wechat.group_reply_to.as_str());
        }

        if !self.reply_to.is_empty() {
            return Some(&self.reply_to);
        }
        if !self.platform.is_read_only() {
            return Some(&self.id);
        }
        contact.default_writable_channel().map(|ch| ch.id.as_str())
    }

    pub fn route(&self, contact: &Contact, cfg: &Config, sender_id: &str, explicit: bool) -> Route {
        let is_group = contact.is_group();
        let sender = (!sender_id.is_empty()).then_some(sender_id);
        let (owner, target) = match self.input_target(contact, cfg) {
            InputTarget::OwnSession(id) => (
                id,
                self.resolve_reply_target(contact, cfg, sender, explicit)
                    .unwrap_or(""),
            ),
            InputTarget::MergeInto(target_id) => (target_id, ""),
            InputTarget::Ignore => ("", ""),
        };
        Route {
            session_id: owner.to_owned(),
            reply_to: target.to_owned(),
            platform: self.platform,
            is_group,
        }
    }

    pub fn display_reply_target(&self) -> String {
        if self.reply_to.is_empty() && !self.platform.is_read_only() {
            self.id.clone()
        } else {
            self.reply_to.clone()
        }
    }
}

/// A person or group chat owning one or more concrete channels.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Contact {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub kind: ContactKind,
    #[serde(default)]
    pub channels: Vec<Channel>,
}

impl Contact {
    pub fn is_group(&self) -> bool {
        self.kind == ContactKind::Group
    }

    pub fn icon(&self) -> &'static str {
        if self.is_group() { "👥" } else { "👤" }
    }

    pub fn channel(&self, id: &str) -> Option<&Channel> {
        self.channels.iter().find(|c| c.id == id)
    }

    pub fn channel_mut(&mut self, id: &str) -> Option<&mut Channel> {
        self.channels.iter_mut().find(|c| c.id == id)
    }

    pub fn channel_title(&self, channel_id: &str) -> String {
        let Some(ch) = self.channel(channel_id) else {
            return channel_id.to_owned();
        };
        let platform = ch.platform;
        let title = platform.chat_name(self.is_group());
        let peers = self.channels.iter().filter(|c| c.platform == platform);
        if peers.clone().count() == 1 {
            return title.into();
        }
        format!(
            "{} {}",
            title,
            peers.take_while(|c| c.id != channel_id).count() + 1
        )
    }

    /// All writable channels with notifications enabled (for CC and notifications).
    pub fn notification_targets(&self) -> Vec<&Channel> {
        self.channels
            .iter()
            .filter(|c| c.allows_notifications())
            .collect()
    }

    /// Preferred default writable outlet for a person (ILink first, then any writable channel).
    pub fn default_writable_channel(&self) -> Option<&Channel> {
        self.channels
            .iter()
            .find(|c| c.platform == Platform::ILink && !c.platform.is_read_only())
            .or_else(|| self.channels.iter().find(|c| !c.platform.is_read_only()))
    }

    pub fn reply_candidates(&self, self_id: &str) -> Vec<(String, String)> {
        self.channels
            .iter()
            .filter(|c| c.id != self_id && !c.platform.is_read_only())
            .map(|c| (c.id.clone(), self.channel_title(&c.id)))
            .collect()
    }

    pub fn material_targets(&self) -> Vec<(String, String)> {
        self.channels
            .iter()
            .filter(|c| c.platform.accepts_materials())
            .map(|c| (c.id.clone(), self.channel_title(&c.id)))
            .collect()
    }
}

/// Unenrolled channel draft stored in config until paired/bound in `bridge-ui`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PendingChannel {
    /// Owning `Contact.id`.
    pub owner: String,
    pub platform: Platform,
    #[serde(default)]
    pub edit: Channel,
}

fn default_health_interval() -> u32 {
    30
}

fn default_health_cooldown() -> u32 {
    30
}

/// How an internal virtual channel is triggered.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum TriggerConfig {
    /// Triggered only manually.
    #[default]
    Manual,
    /// Daily Beijing-time schedule (`HH:MM`; blank means manual only).
    Daily {
        #[serde(default, skip_serializing_if = "String::is_empty")]
        time: String,
    },
    /// Periodic / event-driven self-ops check with cooldown (minutes).
    Health {
        #[serde(default = "default_health_interval")]
        interval_minutes: u32,
        #[serde(default = "default_health_cooldown")]
        cooldown_minutes: u32,
    },
}

impl TriggerConfig {
    pub fn summary(&self) -> String {
        match self {
            Self::Manual => "仅手动触发".into(),
            Self::Daily { time } if time.trim().is_empty() => "每日定时 · 未设时间（仅手动）".into(),
            Self::Daily { time } => format!("每日 {time}"),
            Self::Health {
                interval_minutes,
                cooldown_minutes,
            } => format!("每 {interval_minutes} 分钟巡检 · 冷却 {cooldown_minutes} 分钟"),
        }
    }
}

/// System-owned virtual channel with no external inbound chat peer (`reply_to = ""`).
/// Triggered internally (schedule / health / manual), executes on its own `SessionConfig`,
/// and delivers meaningful output via single-recipient CC.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct VirtualChannel {
    pub id: String,
    pub name: String,
    /// Optional emoji / icon override used by `<contact.icon>` (blank = built-in default).
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub icon: String,
    #[serde(default)]
    pub trigger: TriggerConfig,
    /// Optional single recipient channel ID (e.g. briefing receiver or ops admin).
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub cc_to: String,
    #[serde(default)]
    pub session: SessionConfig,
}

impl VirtualChannel {
    pub fn default_icon(id: &str) -> &'static str {
        match id {
            VIRTUAL_BRIEFING => "📊",
            VIRTUAL_SELF_OPS => "🛠️",
            _ => "🤖",
        }
    }

    pub fn display_icon(&self) -> &str {
        if self.icon.trim().is_empty() {
            Self::default_icon(&self.id)
        } else {
            self.icon.trim()
        }
    }

    pub fn defaults() -> Vec<Self> {
        vec![
            Self {
                id: VIRTUAL_BRIEFING.into(),
                name: "每日简报".into(),
                icon: String::new(),
                trigger: TriggerConfig::Daily {
                    time: String::new(),
                },
                cc_to: String::new(),
                session: SessionConfig {
                    enabled: true,
                    base_instructions: String::new(),
                    native_id: None,
                },
            },
            Self {
                id: VIRTUAL_SELF_OPS.into(),
                name: "Bridge 自我运维".into(),
                icon: String::new(),
                trigger: TriggerConfig::Health {
                    interval_minutes: default_health_interval(),
                    cooldown_minutes: default_health_cooldown(),
                },
                cc_to: String::new(),
                session: SessionConfig {
                    enabled: false,
                    base_instructions: String::new(),
                    native_id: None,
                },
            },
        ]
    }
}
