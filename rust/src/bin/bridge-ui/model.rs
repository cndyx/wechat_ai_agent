//! Editable WinUI configuration. The runtime keeps its existing flat sources.
use bridge::config::{Config, Source, SourceKind};
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum ChannelType {
    #[serde(rename = "ilink")]
    ILink,
    // Pending channels retain their existing YAML names.
    #[serde(rename = "personal")]
    WeChatBot,
    #[serde(rename = "wecom")]
    WeComBot,
}

impl ChannelType {
    pub fn from_kind(kind: SourceKind) -> Option<Self> {
        match kind {
            SourceKind::ILink => Some(Self::ILink),
            SourceKind::Personal | SourceKind::WeChatGroup => Some(Self::WeChatBot),
            SourceKind::WeComPrivate | SourceKind::WeComGroup => Some(Self::WeComBot),
            SourceKind::Briefing => None,
        }
    }

    pub fn chat_name(self, group: bool) -> &'static str {
        match self {
            Self::ILink => "iLink 聊天",
            Self::WeChatBot if group => "个微Bot群聊",
            Self::WeChatBot => "个微Bot私聊",
            Self::WeComBot if group => "企微Bot群聊",
            Self::WeComBot => "企微Bot私聊",
        }
    }

    // Read the shared access setting, never a copy saved on an individual chat.
    pub fn read_only(self, cfg: &Config) -> bool {
        self == Self::WeChatBot && !cfg.personal_wechat_send
    }

    pub fn access_mode(self, cfg: &Config) -> &'static str {
        if self.read_only(cfg) {
            "只读"
        } else {
            "收发"
        }
    }

    pub fn reply_target(self, cfg: &Config, source: &Source) -> String {
        if source.reply_to.is_empty() && !self.read_only(cfg) {
            source.id.clone()
        } else {
            source.reply_to.clone()
        }
    }

    pub fn can_merge(self, is_group: bool) -> bool {
        !is_group && self == Self::WeChatBot
    }

    pub fn accepts_materials(self) -> bool {
        self == Self::ILink
    }

    pub fn merge_hint(self) -> &'static str {
        match self {
            Self::WeChatBot => {
                "收到的资料随目标渠道的下一条请求一起提交。这可以补足 iLink 不能接收转发消息的限制。"
            }
            _ => "收到的资料随目标渠道的下一条请求一起提交。",
        }
    }
}

#[derive(Clone, PartialEq, Serialize, Deserialize)]
pub struct SessionSettings {
    #[serde(rename = "codex_enabled")]
    pub enabled: bool,
    pub role: String,
    pub base_instructions: String,
}

impl From<&Source> for SessionSettings {
    fn from(source: &Source) -> Self {
        Self {
            enabled: source.uses_codex(),
            role: source.role.clone(),
            base_instructions: source.base_instructions.clone(),
        }
    }
}

#[derive(Clone, PartialEq, Serialize, Deserialize)]
pub struct Channel {
    // Index in the source snapshot, valid only for the current load.
    #[serde(skip)]
    pub index: usize,
    #[serde(skip)]
    pub channel_id: String,
    #[serde(rename = "kind")]
    pub channel_type: ChannelType,
    #[serde(flatten)]
    pub session: SessionSettings,
    #[serde(
        rename = "materials_to",
        default,
        skip_serializing_if = "String::is_empty"
    )]
    pub merge_target: String,
    #[serde(default = "enabled")]
    pub merge_enabled: bool,
    #[serde(rename = "reply_to", default, skip_serializing_if = "String::is_empty")]
    pub reply_target: String,
    #[serde(default = "enabled")]
    pub notifications_enabled: bool,
}

fn enabled() -> bool {
    true
}

impl Channel {
    pub fn pending(channel_type: ChannelType, merge_target: String, cfg: &Config) -> Self {
        let merge = channel_type.can_merge(false);
        Self {
            channel_type,
            channel_id: String::new(),
            index: 0,
            session: SessionSettings {
                enabled: !merge,
                role: "default".into(),
                base_instructions: bridge::config::BASE_REF.into(),
            },
            merge_enabled: merge,
            merge_target,
            notifications_enabled: !channel_type.read_only(cfg),
            reply_target: String::new(),
        }
    }

    pub fn show_merge(&self, is_group: bool) -> bool {
        !self.session.enabled && self.channel_type.can_merge(is_group)
    }

    pub fn display_name<'a>(&self, label: &'a str) -> &'a str {
        if self.channel_type == ChannelType::ILink {
            label
                .strip_suffix(" iLink")
                .filter(|s| !s.is_empty())
                .unwrap_or(label)
        } else {
            label
        }
    }

    pub fn label(&self, name: &str) -> String {
        if self.channel_type == ChannelType::ILink {
            format!("{name} iLink")
        } else {
            name.to_owned()
        }
    }
}

#[derive(Clone, PartialEq)]
pub struct Contact {
    pub id: String,
    pub name: String,
    pub is_group: bool,
    pub channels: Vec<Channel>,
}

impl Contact {
    pub fn primary(&self) -> usize {
        self.channels[0].index
    }

    pub fn contains(&self, index: usize) -> bool {
        self.channels.iter().any(|c| c.index == index)
    }

    pub fn channel_title(&self, index: usize) -> String {
        let kind = self
            .channels
            .iter()
            .find(|c| c.index == index)
            .unwrap()
            .channel_type;
        let title = kind.chat_name(self.is_group);
        let peers = self.channels.iter().filter(|c| c.channel_type == kind);
        if peers.clone().count() == 1 {
            return title.into();
        }
        format!(
            "{} {}",
            title,
            peers.take_while(|c| c.index != index).count() + 1
        )
    }

    pub fn reply_targets(&self, cfg: &Config, source: &str) -> Vec<(String, String)> {
        self.channels
            .iter()
            .filter(|c| c.channel_id != source && !c.channel_type.read_only(cfg))
            .map(|c| (c.channel_id.clone(), self.channel_title(c.index)))
            .collect()
    }

    pub fn material_targets(&self) -> Vec<(String, String)> {
        self.channels
            .iter()
            .filter(|c| c.channel_type.accepts_materials())
            .map(|c| (c.channel_id.clone(), self.channel_title(c.index)))
            .collect()
    }

    pub fn from_config(cfg: &Config) -> Vec<Self> {
        let sources = &cfg.sources;
        let mut contacts = Vec::<Self>::new();
        let mut owners = std::collections::HashMap::new();
        for (index, source) in sources.iter().enumerate() {
            let kind = source.kind();
            let Some(channel_type) = ChannelType::from_kind(kind) else {
                continue;
            };
            let is_group = kind.is_group();
            let owner = cfg.contact_id(source);
            let pos = *owners.entry((is_group, owner)).or_insert_with(|| {
                contacts.push(Self {
                    id: owner.to_owned(),
                    name: String::new(),
                    is_group,
                    channels: Vec::new(),
                });
                contacts.len() - 1
            });
            contacts[pos].channels.push(Channel {
                index,
                channel_type,
                channel_id: source.id.clone(),
                session: SessionSettings::from(source),
                merge_target: source.materials_to.clone(),
                merge_enabled: source.merge_enabled.unwrap_or(true),
                reply_target: channel_type.reply_target(cfg, source),
                notifications_enabled: source.allows_notifications(),
            });
        }
        for contact in &mut contacts {
            contact
                .channels
                .sort_by_key(|c| c.channel_type != ChannelType::ILink);
            let primary = &contact.channels[0];
            contact.name = primary
                .display_name(&sources[primary.index].label)
                .to_owned();
        }
        contacts.sort_by_key(|c| c.is_group);
        contacts
    }
}
