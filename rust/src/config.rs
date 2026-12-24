//! Read a Bridge configuration without touching credentials or creating state.
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::{Path, PathBuf},
};

pub const BRIEFING: &str = "daily-briefing";
pub const BASE_REF: &str = "<session.base_instructions>";

// A blank value resets the source. Only a missing key inherits old instructions.
fn read_base<'de, D: serde::Deserializer<'de>>(d: D) -> Result<String, D::Error> {
    let value = String::deserialize(d)?;
    Ok(if value.trim().is_empty() {
        BASE_REF.into()
    } else {
        value
    })
}

pub struct Channel<'a> {
    pub r#type: &'static str,
    pub id: &'a str,
    pub name: Option<&'a str>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SourceKind {
    ILink,
    Personal,
    WeChatGroup,
    WeComPrivate,
    WeComGroup,
    Briefing,
}

impl SourceKind {
    pub fn can_send_notifications(self) -> bool {
        matches!(self, Self::ILink | Self::WeComPrivate | Self::WeComGroup)
    }

    pub fn is_group(self) -> bool {
        matches!(self, Self::WeChatGroup | Self::WeComGroup)
    }

    pub fn channel_name(self) -> &'static str {
        match self {
            Self::ILink => "iLink",
            Self::Personal | Self::WeChatGroup => "个人微信",
            Self::WeComPrivate | Self::WeComGroup => "企业微信",
            Self::Briefing => "每日简报",
        }
    }
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default)]
pub struct Source {
    #[serde(alias = "conversation")]
    pub id: String,
    pub label: String,
    pub prefix: String,
    pub ilink_account: String,
    pub person_id: String,
    pub codex_enabled: Option<bool>,
    pub merge_enabled: Option<bool>,
    pub notifications_enabled: Option<bool>,
    pub materials_to: String,
    pub reply_to: String,
    pub role: String,
    #[serde(deserialize_with = "read_base")]
    pub base_instructions: String,
    #[serde(rename = "instructions")]
    pub(crate) legacy_instructions: String,
    #[serde(alias = "session_id")]
    pub native_id: Option<String>,
}

impl Source {
    pub fn uses_codex(&self) -> bool {
        match self.kind() {
            SourceKind::Briefing => true,
            kind => self.codex_enabled.unwrap_or(kind != SourceKind::Personal),
        }
    }

    pub fn merges_materials(&self) -> bool {
        self.kind() == SourceKind::Personal
            && !self.uses_codex()
            && self.merge_enabled.unwrap_or(true)
            && !self.materials_to.is_empty()
    }

    pub fn allows_notifications(&self) -> bool {
        self.kind().can_send_notifications() && self.notifications_enabled.unwrap_or(true)
    }

    pub(crate) fn can_link(&self, target: &Source) -> bool {
        target.kind() == SourceKind::ILink
            && (self.person_id.is_empty()
                || target.person_id.is_empty()
                || self.person_id == target.person_id)
    }

    pub(crate) fn base_pattern(&self) -> Result<&str> {
        let body = &self.base_instructions;
        ensure!(
            body.matches(BASE_REF).count() <= 1,
            "会话基础指令最多引用一次 {BASE_REF}"
        );
        Ok(if body.trim().is_empty() {
            BASE_REF
        } else {
            body
        })
    }

    fn uses_group_role(&self) -> bool {
        self.kind().is_group() || self.kind() == SourceKind::Briefing
    }

    fn active_role(&self) -> &str {
        if self.base_instructions.trim().is_empty() || self.base_instructions.contains(BASE_REF) {
            &self.role
        } else {
            "custom"
        }
    }

    pub fn role_name(&self) -> String {
        match self.active_role() {
            "private" => "公司私聊",
            "group" => "群聊",
            "general" => "通用助手",
            "custom" => "无预设角色",
            _ if self.uses_group_role() => "默认 · 群聊",
            _ => "默认 · 私聊",
        }
        .into()
    }

    pub fn effective_role<'a>(&self, cfg: &'a Config) -> Result<&'a str> {
        let base = match self.active_role() {
            "default" if self.uses_group_role() => &cfg.instructions,
            "default" | "private" => &cfg.private_instructions,
            "group" => &cfg.instructions,
            "general" => &cfg.general_instructions,
            "custom" => "",
            role => anyhow::bail!("未知角色 {role}"),
        };
        Ok(base.trim())
    }

    pub fn kind(&self) -> SourceKind {
        match self.id.as_str() {
            BRIEFING => SourceKind::Briefing,
            s if s.starts_with("ilink:") => SourceKind::ILink,
            s if s.starts_with("wecom:group:") => SourceKind::WeComGroup,
            s if s.starts_with("wecom:") => SourceKind::WeComPrivate,
            s if s.ends_with("@chatroom") => SourceKind::WeChatGroup,
            _ => SourceKind::Personal,
        }
    }

    fn prepare(&mut self, prefix: &str) -> Result<()> {
        let kind = self.kind();
        ensure!(
            !self.id.is_empty() && !self.id.contains(char::is_whitespace),
            "消息入口 ID 不能为空或包含空白"
        );
        ensure!(
            !self.label.trim().is_empty() && !self.label.contains(['\r', '\n']),
            "来源名称须为单行非空文本"
        );
        if kind == SourceKind::ILink {
            let (account, peer) = self.id["ilink:".len()..]
                .split_once(':')
                .context("iLink 入口缺少联系人 ID")?;
            ensure!(
                !account.is_empty()
                    && account.len() <= 64
                    && account
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
                    && !peer.is_empty()
                    && account == self.ilink_account,
                "iLink 入口和接入账号不匹配"
            );
        } else {
            ensure!(
                self.ilink_account.is_empty(),
                "只有 iLink 入口可以指定 iLink 账号"
            );
        }
        if matches!(kind, SourceKind::WeComPrivate | SourceKind::WeComGroup) {
            let peer = self
                .id
                .strip_prefix("wecom:group:")
                .unwrap_or(&self.id["wecom:".len()..]);
            ensure!(!peer.is_empty() && !peer.contains(':'), "企微入口格式错误");
        }
        if kind == SourceKind::WeChatGroup {
            self.prefix = prefix.to_owned();
        }
        if kind == SourceKind::Personal {
            // Python's only link was named reply_to but identified the material inbox.
            if self.person_id.is_empty() && self.materials_to.is_empty() {
                self.materials_to = std::mem::take(&mut self.reply_to);
            }
        } else {
            ensure!(
                self.materials_to.is_empty(),
                "只有个人微信私聊可指定资料转入目标"
            );
        }
        let old = std::mem::take(&mut self.legacy_instructions);
        if self.base_instructions.is_empty() {
            if self.role.is_empty() && !old.trim().is_empty() {
                self.role = ["default", "private", "group", "general"]
                    .into_iter()
                    .find(|name| old.starts_with(&format!("<role.{name}>")))
                    .unwrap_or("custom")
                    .into();
            }
            let text = old
                .strip_prefix(&format!("<role.{}>", self.role))
                .unwrap_or(&old)
                .trim();
            self.base_instructions = BASE_REF.into();
            if !text.is_empty() {
                self.base_instructions.push('\n');
                self.base_instructions.push_str(text);
            }
        }
        if self.role.is_empty() {
            self.role = "default".into();
        }
        self.base_pattern()?;
        Ok(())
    }
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default)]
pub struct DailyBriefing {
    pub recipients: Vec<String>,
    pub role: String,
    #[serde(deserialize_with = "read_base")]
    pub base_instructions: String,
    #[serde(rename = "instructions")]
    legacy_instructions: String,
    pub time: String,
    pub additional_histories: Vec<PathBuf>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default)]
struct AiBot {
    // A v1.1 group destination may not yet have a source row.
    chat_id: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct Config {
    pub account: String,
    #[serde(default)]
    pub wechat_account: String,
    #[serde(default)]
    pub channel_names: BTreeMap<String, String>,
    pub personal_wechat_send: bool,
    pub sources: Vec<Source>,
    #[serde(default = "default_state_dir")]
    pub state_dir: PathBuf,
    #[serde(default = "default_working_directory")]
    pub working_directory: PathBuf,
    #[serde(default = "default_backend")]
    pub backend: String,
    #[serde(default)]
    pub model: String,
    #[serde(default)]
    pub codex_project_id: String,
    #[serde(default = "default_prefix")]
    pub group_prefix: String,
    #[serde(default)]
    pub group_reply_to: String,
    #[serde(default)]
    pub group_notice_to: String,
    #[serde(default)]
    pub discover_groups: bool,
    #[serde(default)]
    pub prefer_group_sender: bool,
    #[serde(default)]
    pub instructions: String,
    #[serde(default)]
    pub private_instructions: String,
    #[serde(default)]
    pub general_instructions: String,
    #[serde(default)]
    pub added_prompts: BTreeMap<String, String>,
    #[serde(default)]
    pub daily_briefing: DailyBriefing,
    #[serde(default)]
    aibot: AiBot,
}

fn default_state_dir() -> PathBuf {
    "relay-data".into()
}
fn default_working_directory() -> PathBuf {
    "agent-workspace".into()
}
fn default_backend() -> String {
    "codex".into()
}
fn default_prefix() -> String {
    "/ai".into()
}

impl Config {
    pub fn channel<'a>(&'a self, source: &'a Source) -> Channel<'a> {
        let kind = source.kind();
        let id = match kind {
            SourceKind::ILink => source.ilink_account.as_str(),
            SourceKind::Personal | SourceKind::WeChatGroup if !self.wechat_account.is_empty() => {
                self.wechat_account.as_str()
            }
            SourceKind::Personal | SourceKind::WeChatGroup => self.account.as_str(),
            _ => "",
        };
        Channel {
            r#type: kind.channel_name(),
            id,
            name: self
                .channel_names
                .get(id)
                .map(String::as_str)
                .filter(|s| !id.is_empty() && !s.is_empty()),
        }
    }

    pub fn backend_name(&self) -> &'static str {
        if self.backend == "codex" {
            "Codex"
        } else {
            "OpenCode"
        }
    }

    /// A standalone template file replaces the old dictionary only in memory.
    pub fn load_with_templates(path: impl AsRef<Path>, templates: Option<&Path>) -> Result<Self> {
        let mut cfg = Self::load(path)?;
        if let Some(file) = templates {
            let text = fs::read_to_string(file).context("无法读取模板文件")?;
            cfg.added_prompts = serde_yaml_ng::from_str(&text).context("模板 YAML 格式错误")?;
            // Role text is literal. It belongs to the role, never to the template catalog.
            for (key, role) in [
                ("role.private", &mut cfg.private_instructions),
                ("role.group", &mut cfg.instructions),
                ("role.general", &mut cfg.general_instructions),
            ] {
                if let Some(text) = cfg.added_prompts.remove(key) {
                    *role = text;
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

    pub fn parse(text: &str, dir: &Path) -> Result<Self> {
        let mut config: Config = serde_yaml_ng::from_str(text).context("配置 YAML 格式错误")?;
        config.working_directory = dir.join(&config.working_directory);
        config.state_dir = dir.join(&config.state_dir);
        for path in &mut config.daily_briefing.additional_histories {
            *path = dir.join(&*path);
        }
        ensure!(
            !config.personal_wechat_send,
            "当前个人微信 Bot 仅支持只读接入"
        );
        ensure!(!config.account.trim().is_empty(), "账号目录不能为空");
        ensure!(
            matches!(config.backend.as_str(), "codex" | "opencode"),
            "模型后端须为 codex 或 opencode"
        );
        ensure!(
            !config.group_prefix.is_empty() && !config.group_prefix.contains(char::is_whitespace),
            "群聊触发前缀不能为空或包含空白"
        );
        let mut ids = BTreeSet::new();
        for source in &mut config.sources {
            ensure!(source.id != BRIEFING, "每日简报由 daily_briefing 配置");
            source.prepare(&config.group_prefix)?;
            ensure!(ids.insert(&source.id), "消息入口 ID 重复");
        }
        config.validate_routes()?;
        let daily = &mut config.daily_briefing;
        if !daily.recipients.is_empty() {
            let mut source = Source {
                id: BRIEFING.into(),
                label: "每日简报".into(),
                role: daily.role.clone(),
                base_instructions: daily.base_instructions.clone(),
                legacy_instructions: std::mem::take(&mut daily.legacy_instructions),
                ..Source::default()
            };
            source.prepare(&config.group_prefix)?;
            daily.role.clone_from(&source.role);
            daily
                .base_instructions
                .clone_from(&source.base_instructions);
            config.sources.push(source);
        }
        Ok(config)
    }

    pub fn source(&self, id: &str) -> Option<&Source> {
        self.sources.iter().find(|source| source.id == id)
    }

    /// Group replies and copies follow the person, regardless of the material inbox.
    // Older private WeChat pairs use the linked iLink channel as their contact.
    // A group's reply destination never determines its identity.
    pub fn contact_id<'a>(&'a self, source: &'a Source) -> &'a str {
        let anchor = if source.kind() == SourceKind::Personal && source.person_id.is_empty() {
            self.source(&source.materials_to).unwrap_or(source)
        } else {
            source
        };
        if anchor.person_id.is_empty() {
            &anchor.id
        } else {
            &anchor.person_id
        }
    }

    pub(crate) fn person_ilink(&self, source: &Source) -> Option<&Source> {
        if source.kind() != SourceKind::Personal {
            return None;
        }
        let person = if source.person_id.is_empty() {
            // Historical pairs have no person_id. The paired account may already have one.
            let anchor = self.source(&source.materials_to)?;
            if anchor.person_id.is_empty() {
                return Some(anchor);
            }
            &anchor.person_id
        } else {
            &source.person_id
        };
        self.sources
            .iter()
            .find(|s| s.kind() == SourceKind::ILink && &s.person_id == person)
    }

    pub fn personal_reply_to(&self, source: &Source) -> Option<&Source> {
        self.source(&source.reply_to)
            .or_else(|| self.person_ilink(source))
    }

    pub(crate) fn owns_session(&self, source: &Source) -> bool {
        source.uses_codex()
            && (source.kind() != SourceKind::Personal || self.personal_reply_to(source).is_some())
    }

    fn validate_routes(&self) -> Result<()> {
        let ilink = |id| {
            self.source(id)
                .is_some_and(|s| s.kind() == SourceKind::ILink)
        };
        let outlet = |id: &str| {
            self.source(id).is_some_and(|s| {
                matches!(
                    s.kind(),
                    SourceKind::ILink | SourceKind::WeComPrivate | SourceKind::WeComGroup
                )
            }) || (!self.aibot.chat_id.is_empty()
                && id.strip_prefix("wecom:") == Some(self.aibot.chat_id.as_str()))
        };
        for target in [&self.group_reply_to, &self.group_notice_to] {
            ensure!(target.is_empty() || outlet(target), "默认消息出口尚未接入");
        }
        if self.discover_groups && self.aibot.chat_id.is_empty() {
            ensure!(
                !self.group_notice_to.is_empty() && !self.group_reply_to.is_empty(),
                "发现新群时须指定通知和回复出口"
            );
        }
        for source in &self.sources {
            if source.kind() == SourceKind::Personal && !source.materials_to.is_empty() {
                ensure!(
                    self.source(&source.materials_to)
                        .is_some_and(|target| source.can_link(target)),
                    "个微Bot私聊须选择本人的 iLink 聊天"
                );
            }
            if source.kind() == SourceKind::WeChatGroup {
                ensure!(
                    outlet(self.group_target(source)),
                    "个人微信群须指定可用的回复出口"
                );
            } else if !source.reply_to.is_empty() {
                ensure!(outlet(&source.reply_to), "回复目标须为已接入的可发送渠道");
                if !source.kind().is_group() {
                    ensure!(
                        self.source(&source.reply_to).is_some_and(|to| {
                            !to.kind().is_group() && self.contact_id(source) == self.contact_id(to)
                        }),
                        "私聊回复须选择同一联系人的渠道"
                    );
                }
            }
        }
        let mut seen = BTreeSet::new();
        for recipient in &self.daily_briefing.recipients {
            ensure!(ilink(recipient), "简报接收组须使用已接入的 iLink 入口");
            ensure!(seen.insert(recipient), "简报接收组存在重复入口");
        }
        Ok(())
    }

    pub(crate) fn group_target<'a>(&'a self, source: &'a Source) -> &'a str {
        if source.reply_to.is_empty() {
            &self.group_reply_to
        } else {
            &source.reply_to
        }
    }
}
