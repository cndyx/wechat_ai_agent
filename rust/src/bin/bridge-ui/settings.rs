//! Only the separate Bridge 2 configuration is writable from this panel.
use super::model::{Channel, ChannelType, Contact, SessionSettings};
use anyhow::{Context, Result, ensure};
use bridge::{
    config::{Config, Source, SourceKind},
    service::Service,
    state::State,
};
use serde_yaml_ng::Value;
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
};

#[derive(Clone, PartialEq)]
pub struct Settings {
    pub model: String,
    pub prefix: String,
    pub group_reply_to: String,
    pub prefer_group_sender: bool,
    pub contacts: Vec<Contact>,
    pub briefing: Option<SessionSettings>,
    pub pending_channels: Vec<PendingChannel>,
    pub channel_change: Option<ChannelChange>,
    pub recipients: Vec<String>,
    pub briefing_time: String,
    path: PathBuf,
    original: String,
}

// A channel without a platform ID is only visible to the panel, never to the listener.
#[derive(Clone, PartialEq, serde::Deserialize, serde::Serialize)]
pub struct PendingChannel {
    pub owner: String,
    #[serde(flatten)]
    pub edit: Channel,
}

#[derive(Clone, PartialEq)]
pub enum ChannelChange {
    Add {
        members: Vec<usize>,
        id: String,
        pending: usize,
    },
    Delete(usize),
}

impl ChannelChange {
    fn apply(&self, raw: &mut Value, old: &Config, slots: &mut Vec<PendingChannel>) -> Result<()> {
        match self {
            Self::Add {
                members,
                id,
                pending,
            } => {
                let slot = slots.remove(*pending);
                let target = &slot.edit.merge_target;
                ensure!(old.source(id).is_none(), "此渠道已接入，请勿重复添加");
                let primary = &old.sources[members[0]];
                let person = if primary.person_id.is_empty() {
                    bridge::ilink::account_id(&primary.id)
                } else {
                    primary.person_id.clone()
                };
                let name = primary
                    .label
                    .strip_suffix(" iLink")
                    .unwrap_or(&primary.label);
                let mut row = serde_yaml_ng::to_value(&slot.edit)?;
                row.as_mapping_mut().unwrap().remove("kind");
                row["person_id"] = person.as_str().into();
                row["id"] = id.as_str().into();
                if let Some(account) = id.strip_prefix("ilink:").and_then(|s| s.split(':').next()) {
                    ensure!(
                        slot.edit.channel_type == ChannelType::ILink,
                        "请先选择 iLink 聊天"
                    );
                    row["ilink_account"] = account.into();
                    row["label"] = format!("{name} iLink").into();
                } else {
                    ensure!(
                        slot.edit.channel_type == ChannelType::WeChatBot
                            && id.starts_with("wxid_")
                            && !id.contains(['@', ':']),
                        "请选择微信联系人"
                    );
                    ensure!(
                        members.iter().any(|&i| old.sources[i].id == *target
                            && old.sources[i].kind() == SourceKind::ILink),
                        "请选择本人的 iLink 聊天"
                    );
                    row["label"] = name.into();
                }
                for &i in members {
                    let existing = &old.sources[i];
                    let row = &mut raw["sources"][i];
                    if existing.kind() == SourceKind::Personal
                        && existing.person_id.is_empty()
                        && row["materials_to"].as_str().unwrap_or_default().is_empty()
                        && !existing.materials_to.is_empty()
                    {
                        row.as_mapping_mut().unwrap().remove("reply_to");
                        row["materials_to"] = existing.materials_to.as_str().into();
                    }
                    row["person_id"] = person.as_str().into();
                }
                raw["sources"]
                    .as_sequence_mut()
                    .context("缺少来源列表")?
                    .push(row);
            }
            Self::Delete(index) => {
                let id = &old.sources[*index].id;
                ensure!(
                    id != &old.group_reply_to
                        && id != &old.group_notice_to
                        && !old.sources.iter().any(|s| s.id != *id && s.reply_to == *id),
                    "这个渠道仍是回复或通知目标，请先更换目标渠道"
                );
                ensure!(
                    !old.daily_briefing.recipients.contains(id),
                    "请先从每日简报接收组移除此渠道"
                );
                ensure!(
                    !old.sources.iter().any(|s| s.materials_to == *id),
                    "个微Bot私聊正在使用此渠道，请先更换目标渠道或删除关联的个微渠道"
                );
                for slot in slots {
                    if slot.owner == *id {
                        let people = Contact::from_config(old);
                        let next = people
                            .iter()
                            .find(|p| p.contains(*index))
                            .and_then(|p| p.channels.iter().find(|c| c.index != *index))
                            .context("请先处理该联系人的待接入渠道")?;
                        slot.owner.clone_from(&next.channel_id);
                    }
                    if slot.edit.merge_target == *id {
                        slot.edit.merge_target.clear();
                    }
                    if slot.edit.reply_target == *id {
                        slot.edit.reply_target.clear();
                    }
                }
                raw["sources"]
                    .as_sequence_mut()
                    .context("缺少来源列表")?
                    .remove(*index);
            }
        }
        Ok(())
    }
}

impl SessionSettings {
    fn apply(&self, row: &mut Value, source: &Source) {
        if self.enabled != source.uses_codex() {
            row["codex_enabled"] = self.enabled.into();
        }
        if self.role != source.role || self.base_instructions != source.base_instructions {
            row["role"] = self.role.as_str().into();
            row["base_instructions"] = self.base_instructions.as_str().into();
            if let Some(fields) = row.as_mapping_mut() {
                fields.remove("instructions");
            }
        }
    }
}

impl Contact {
    fn apply(&self, raw: &mut Value, old: &Config) -> Result<()> {
        let primary = &self.channels[0];
        let renamed = self.name != primary.display_name(&old.sources[primary.index].label);
        if renamed {
            ensure!(!self.name.trim().is_empty(), "请填写名称");
        }
        for c in &self.channels {
            let source = &old.sources[c.index];
            let row = &mut raw["sources"][c.index];
            if renamed {
                row["label"] = c.label(self.name.trim()).into();
            }
            if c.merge_target != source.materials_to {
                ensure!(
                    c.channel_type.can_merge(self.is_group)
                        && self
                            .channels
                            .iter()
                            .any(|other| other.channel_id == c.merge_target
                                && other.channel_type.accepts_materials()),
                    "请选择此人的 iLink 聊天"
                );
                if source.person_id.is_empty() {
                    if row["materials_to"].as_str().unwrap_or_default().is_empty() {
                        row.as_mapping_mut().unwrap().remove("reply_to");
                    }
                    if let Some(target) = old.source(&c.merge_target)
                        && !target.person_id.is_empty()
                    {
                        row["person_id"] = target.person_id.as_str().into();
                    }
                }
                row["materials_to"] = c.merge_target.as_str().into();
            }
            if c.reply_target != c.channel_type.reply_target(old, source) {
                if c.reply_target == c.channel_id {
                    row.as_mapping_mut().unwrap().remove("reply_to");
                } else {
                    if !self.is_group && !c.reply_target.is_empty() {
                        ensure!(
                            self.channels
                                .iter()
                                .any(|other| other.channel_id == c.reply_target
                                    && !other.channel_type.read_only(old)),
                            "请选择此联系人的可发送渠道"
                        );
                    }
                    if source.kind() == SourceKind::Personal && !c.merge_target.is_empty() {
                        row["materials_to"] = c.merge_target.as_str().into();
                    }
                    row["reply_to"] = c.reply_target.as_str().into();
                }
            }
            if c.merge_enabled != source.merge_enabled.unwrap_or(true) {
                row["merge_enabled"] = c.merge_enabled.into();
            }
            if c.notifications_enabled != source.allows_notifications() {
                row["notifications_enabled"] = c.notifications_enabled.into();
            }
            c.session.apply(row, source);
        }
        Ok(())
    }
}

impl Settings {
    pub fn channel_count(&self, kind: ChannelType, group: bool) -> usize {
        self.contacts
            .iter()
            .filter(|c| c.is_group == group)
            .flat_map(|contact| &contact.channels)
            .filter(|channel| channel.channel_type == kind)
            .count()
    }

    pub fn channels(&self) -> impl Iterator<Item = &Channel> {
        self.contacts.iter().flat_map(|contact| &contact.channels)
    }

    pub fn channel(&self, index: usize) -> Option<&Channel> {
        self.channels().find(|c| c.index == index)
    }

    pub fn channel_mut(&mut self, index: usize) -> Option<&mut Channel> {
        self.contacts
            .iter_mut()
            .flat_map(|contact| &mut contact.channels)
            .find(|c| c.index == index)
    }

    pub fn load(path: &Path) -> Result<Self> {
        let path = std::path::absolute(path)?;
        let original = fs::read_to_string(&path).context("无法读取面板配置")?;
        let cfg = Config::parse(&original, path.parent().context("配置目录无效")?)?;
        #[derive(serde::Deserialize)]
        struct PanelConfig {
            #[serde(default)]
            pending_channels: Vec<PendingChannel>,
        }
        Ok(Self {
            pending_channels: serde_yaml_ng::from_str::<PanelConfig>(&original)?.pending_channels,
            contacts: Contact::from_config(&cfg),
            model: cfg.model,
            prefix: cfg.group_prefix,
            group_reply_to: cfg.group_reply_to,
            prefer_group_sender: cfg.prefer_group_sender,
            briefing: cfg
                .sources
                .iter()
                .find(|s| s.kind() == SourceKind::Briefing)
                .map(SessionSettings::from),
            channel_change: None,
            recipients: cfg.daily_briefing.recipients,
            briefing_time: cfg.daily_briefing.time,
            path,
            original,
        })
    }

    pub fn save(&mut self, templates: Option<&Path>) -> Result<()> {
        ensure!(
            self.path.file_name().is_some_and(|n| n == "bridge2.yaml") && !self.path.is_symlink(),
            "面板仅能写入独立的 bridge2.yaml"
        );
        let dir = self.path.parent().context("配置目录无效")?;
        let old = Config::parse(&self.original, dir)?;
        let mut raw: Value = serde_yaml_ng::from_str(&self.original)?;
        raw["model"] = self.model.trim().into();
        raw["group_prefix"] = self.prefix.trim().into();
        raw["group_reply_to"] = self.group_reply_to.trim().into();
        raw["prefer_group_sender"] = self.prefer_group_sender.into();
        let time = self.briefing_time.trim();
        ensure!(
            time.is_empty()
                || (time.len() == 5 && chrono::NaiveTime::parse_from_str(time, "%H:%M").is_ok()),
            "每日简报时间应为 HH:MM，留空仅手动执行"
        );
        if self.recipients != old.daily_briefing.recipients || time != old.daily_briefing.time {
            raw["daily_briefing"]["recipients"] = serde_yaml_ng::to_value(&self.recipients)?;
            raw["daily_briefing"]["time"] = time.into();
        }
        for contact in &self.contacts {
            contact.apply(&mut raw, &old)?;
        }
        if let Some(briefing) = &self.briefing
            && let Some(source) = old.source(bridge::config::BRIEFING)
        {
            briefing.apply(&mut raw["daily_briefing"], source);
        }
        let mut slots = self.pending_channels.clone();
        if let Some(change) = &self.channel_change {
            change.apply(&mut raw, &old, &mut slots)?;
        }
        if slots.is_empty() {
            raw.as_mapping_mut().unwrap().remove("pending_channels");
        } else {
            raw["pending_channels"] = serde_yaml_ng::to_value(slots)?;
        }

        // Keep relative state and workspace paths anchored to the original directory.
        let mut file = tempfile::NamedTempFile::new_in(dir)?;
        file.write_all(serde_yaml_ng::to_string(&raw)?.as_bytes())?;
        file.as_file().sync_all()?;
        let cfg = Config::load_with_templates(file.path(), templates)?;
        let state = State::load(&cfg)?;
        let service = Service::new(cfg, state)?;
        for source in &service.config.sources {
            service.templates.base(&service.config, source)?;
        }
        ensure!(
            fs::read(&self.path)? == self.original.as_bytes(),
            "配置已在外部修改，请重新加载后再保存"
        );
        file.persist(&self.path).context("替换配置失败")?;
        *self = Self::load(&self.path)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE: &str = r#"
account: test
personal_wechat_send: false
sources:
  - conversation: ilink:a:peer
    person_id: same
    label: 示例
    ilink_account: a
    instructions: "<role.private>\n旧正文"
    extra: keep
  - id: wxid_test
    label: 微信
    materials_to: ilink:a:peer
  - id: ilink:b:other
    person_id: same
    label: 另一入口
    ilink_account: b
daily_briefing:
  recipients: [ilink:a:peer]
  time: '20:00'
  extra: 42
"#;

    #[test]
    fn changing_an_inbox_does_not_overwrite_an_explicit_reply_or_create_one_from_a_legacy_pair()
    -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("bridge2.yaml");
        for (fields, expected_reply) in [
            ("reply_to: ilink:a:peer", ""),
            ("materials_to: ''\n    reply_to: ilink:a:peer", ""),
            (
                "person_id: same\n    materials_to: ilink:a:peer\n    reply_to: ilink:a:peer",
                "ilink:a:peer",
            ),
        ] {
            fs::write(&path, SAMPLE.replace("materials_to: ilink:a:peer", fields))?;
            let mut settings = Settings::load(&path)?;
            settings.channel_mut(1).unwrap().merge_target = "ilink:b:other".into();
            settings.save(None)?;
            let cfg = Config::load(&path)?;
            let wx = cfg.source("wxid_test").unwrap();
            assert_eq!(wx.person_id, "same");
            assert_eq!(wx.materials_to, "ilink:b:other");
            assert_eq!(wx.reply_to, expected_reply);
            assert_eq!(cfg.personal_reply_to(wx).unwrap().id, "ilink:a:peer");
        }
        Ok(())
    }

    #[test]
    fn replies_can_switch_channels_without_changing_the_material_inbox() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("bridge2.yaml");
        fs::write(&path, SAMPLE)?;
        let mut settings = Settings::load(&path)?;
        settings.channel_mut(0).unwrap().reply_target = "ilink:b:other".into();
        settings.save(None)?;
        assert_eq!(settings.channel(0).unwrap().reply_target, "ilink:b:other");
        assert_eq!(settings.channel(1).unwrap().merge_target, "ilink:a:peer");
        settings.channel_mut(0).unwrap().reply_target = "ilink:a:peer".into();
        settings.save(None)?;
        assert_eq!(settings.channel(0).unwrap().reply_target, "ilink:a:peer");
        let saved = fs::read_to_string(&path)?;
        for id in ["wxid_test", "ilink:unknown:peer"] {
            settings.channel_mut(0).unwrap().reply_target = id.into();
            assert!(settings.save(None).is_err());
            assert_eq!(fs::read_to_string(&path)?, saved);
        }
        Ok(())
    }

    #[test]
    fn saves_roles_routes_and_schedule_without_losing_other_fields() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("bridge2.yaml");
        fs::write(&path, SAMPLE)?;
        let mut settings = Settings::load(&path)?;
        assert_eq!(
            settings.channel_mut(0).unwrap().session.base_instructions,
            "<session.base_instructions>\n旧正文"
        );
        settings.channel_mut(0).unwrap().session.role = "general".into();
        settings.channel_mut(0).unwrap().session.base_instructions =
            "<session.base_instructions>\n新正文".into();
        settings.channel_mut(1).unwrap().merge_target = "ilink:b:other".into();
        settings.briefing.as_mut().unwrap().role = "group".into();
        settings.briefing_time = "19:30".into();
        settings.save(None)?;
        let raw: Value = serde_yaml_ng::from_str(&fs::read_to_string(path)?)?;
        assert!(raw["sources"][0].get("instructions").is_none());
        assert_eq!(raw["sources"][0]["role"], "general");
        assert_eq!(
            raw["sources"][0]["base_instructions"],
            "<session.base_instructions>\n新正文"
        );
        assert_eq!(
            settings.channel_mut(0).unwrap().session.base_instructions,
            "<session.base_instructions>\n新正文"
        );
        assert_eq!(raw["sources"][0]["extra"], "keep");
        assert_eq!(raw["sources"][1]["materials_to"], "ilink:b:other");
        assert_eq!(raw["daily_briefing"]["role"], "group");
        assert_eq!(
            raw["daily_briefing"]["base_instructions"],
            bridge::config::BASE_REF
        );
        assert_eq!(settings.briefing.as_mut().unwrap().role, "group");
        assert_eq!(raw["daily_briefing"]["extra"], 42);
        assert_eq!(settings.briefing_time, "19:30");
        Ok(())
    }

    #[test]
    fn rejects_other_files_invalid_routes_and_stale_edits() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let other = dir.path().join("demo.yaml");
        fs::write(&other, SAMPLE)?;
        assert!(Settings::load(&other)?.save(None).is_err());
        assert_eq!(fs::read_to_string(&other)?, SAMPLE);
        let path = dir.path().join("bridge2.yaml");
        fs::write(&path, SAMPLE)?;
        let mut settings = Settings::load(&path)?;
        settings.channel_mut(1).unwrap().merge_target = "missing".into();
        assert!(settings.save(None).is_err());
        assert_eq!(fs::read_to_string(&path)?, SAMPLE);
        settings.channel_mut(1).unwrap().merge_target = "ilink:b:other".into();
        let external = format!("{SAMPLE}\n# external");
        fs::write(&path, &external)?;
        assert!(settings.save(None).is_err());
        assert_eq!(fs::read_to_string(path)?, external);
        Ok(())
    }
}
