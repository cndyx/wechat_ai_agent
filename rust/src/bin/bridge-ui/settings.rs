//! Editable Bridge 2.0 configuration backed directly by the shared `bridge::model` types.
use anyhow::{Context, Result, ensure};
use bridge::{
    config::Config,
    model::Platform,
    prompt,
    service::Service,
    state::State,
};
pub use bridge::model::PendingChannel;
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
};

#[derive(Clone, PartialEq, Eq)]
pub enum ChannelChange {
    Add {
        contact_id: String,
        channel_id: String,
        pending: usize,
    },
    Delete {
        contact_id: String,
        channel_id: String,
    },
}

#[derive(Clone, PartialEq, Eq)]
pub struct Settings {
    pub config: Config,
    pub pending_channels: Vec<PendingChannel>,
    pub channel_change: Option<ChannelChange>,
    path: PathBuf,
    original: String,
}

impl Settings {
    pub fn load(path: &Path) -> Result<Self> {
        let path = std::path::absolute(path)?;
        let original = fs::read_to_string(&path).context("无法读取配置文件")?;
        let mut config = Config::parse_raw(&original)?;
        let contacts: std::collections::BTreeSet<_> =
            config.contacts.iter().map(|c| c.id.as_str()).collect();
        let pending_channels = std::mem::take(&mut config.pending_channels)
            .into_iter()
            .filter(|p| contacts.contains(p.owner.as_str()))
            .collect();
        Ok(Self {
            config,
            pending_channels,
            channel_change: None,
            path,
            original,
        })
    }

    pub fn channel_count(&self, platform: Platform, is_group: bool) -> usize {
        self.config
            .all_channels()
            .filter(|(c, ch)| c.is_group() == is_group && ch.platform == platform)
            .count()
    }

    fn apply_change(&self, cfg: &mut Config, slots: &mut Vec<PendingChannel>) -> Result<()> {
        let Some(change) = &self.channel_change else {
            return Ok(());
        };
        match change {
            ChannelChange::Add {
                contact_id,
                channel_id,
                pending,
            } => {
                let slot = slots.remove(*pending);
                ensure!(
                    cfg.channel(channel_id).is_none(),
                    "此渠道已接入，请勿重复添加"
                );
                let mut ch = slot.edit;
                ch.id = channel_id.clone();
                ch.platform = slot.platform;
                match slot.platform {
                    Platform::ILink => {
                        ensure!(
                            channel_id
                                .strip_prefix("ilink:")
                                .and_then(|s| s.split_once(':'))
                                .is_some_and(|(a, p)| !a.is_empty() && !p.is_empty()),
                            "请先选择 iLink 聊天"
                        );
                    }
                    Platform::WeChat => {
                        ensure!(cfg.wechat.is_configured(), "请先配置个人微信 Bot");
                        let contact = cfg.contact(contact_id).context("找不到目标联系人")?;
                        if contact.is_group() {
                            ensure!(
                                channel_id.ends_with("@chatroom") && !channel_id.contains(':'),
                                "请输入有效的微信群 ID（以 @chatroom 结尾）"
                            );
                        } else {
                            ensure!(
                                channel_id.starts_with("wxid_") && !channel_id.contains(['@', ':']),
                                "请选择微信联系人"
                            );
                            ensure!(
                                contact
                                    .channel(&ch.merge_into)
                                    .is_some_and(|t| t.platform.accepts_materials()),
                                "请选择本人的 iLink 聊天"
                            );
                        }
                    }
                    Platform::WeCom => anyhow::bail!("当前面板暂不支持直接新增企微渠道"),
                }
                let contact = cfg.contact_mut(contact_id).context("找不到目标联系人")?;
                contact.channels.push(ch);
            }
            ChannelChange::Delete {
                contact_id,
                channel_id,
            } => {
                ensure!(
                    channel_id != &cfg.wechat.group_reply_to
                        && channel_id != &cfg.wechat.group_notice_to
                        && !cfg
                            .all_channels()
                            .any(|(_, ch)| ch.id != *channel_id && ch.reply_to == *channel_id),
                    "这个渠道仍是回复或通知目标，请先更换目标渠道"
                );
                ensure!(
                    !cfg
                        .virtual_channels
                        .iter()
                        .any(|vc| vc.cc_to == *channel_id),
                    "请先更换引用此渠道的虚拟会话抄送对象"
                );
                ensure!(
                    !cfg
                        .all_channels()
                        .any(|(_, ch)| ch.merge_into == *channel_id),
                    "个微Bot私聊正在使用此渠道，请先更换目标渠道或删除关联的个微渠道"
                );
                for slot in slots.iter_mut() {
                    if slot.edit.merge_into == *channel_id {
                        slot.edit.merge_into.clear();
                    }
                    if slot.edit.reply_to == *channel_id {
                        slot.edit.reply_to.clear();
                    }
                }
                if let Some(contact) = cfg.contact_mut(contact_id) {
                    contact.channels.retain(|ch| ch.id != *channel_id);
                    if contact.channels.is_empty() {
                        slots.retain(|slot| slot.owner != *contact_id);
                        cfg.contacts.retain(|c| c.id != *contact_id);
                    }
                }
            }
        }
        Ok(())
    }

    pub fn save(&mut self, templates: Option<&Path>) -> Result<()> {
        let dir = self.path.parent().context("无配置目录")?;
        let mut next = self.config.clone();
        let mut slots = self.pending_channels.clone();
        self.apply_change(&mut next, &mut slots)?;
        next.prepare_and_validate()?;

        next.pending_channels = slots;
        let serialized = serde_yaml_ng::to_string(&next)?;

        // Validate the serialized file in the same directory so relative paths resolve identically.
        let mut file = tempfile::NamedTempFile::new_in(dir)?;
        file.write_all(serialized.as_bytes())?;
        file.as_file().sync_all()?;
        let loaded = Config::load_with_templates(file.path(), templates)?;
        let state = State::load(&loaded)?;
        let service = Service::new(loaded, state)?;
        for (_, ch) in service.config.all_channels() {
            prompt::build_base_instructions(&service.config, &ch.id, &service.templates)?;
        }
        for vc in &service.config.virtual_channels {
            if vc.session.enabled {
                prompt::build_base_instructions(&service.config, &vc.id, &service.templates)?;
            }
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
state_dir: state
working_directory: .
wechat:
  account: wxid_host
  name: 微信小号
  group_prefix: /ai
  group_reply_to: ilink:a:peer
  prefer_group_sender: true
wecom:
  name: 企微
contacts:
  - id: person-a
    name: 甲
    kind: person
    channels:
      - id: ilink:a:peer
        platform: ilink
      - id: wxid_a
        platform: wechat
        session: { enabled: false }
        merge_enabled: true
        merge_into: ilink:a:peer
        notifications: false
      - id: wecom:a
        platform: wecom
  - id: person-b
    name: 乙
    kind: person
    channels:
      - id: ilink:b:peer
        platform: ilink
  - id: group-1
    name: 项目群
    kind: group
    channels:
      - id: 100@chatroom
        platform: wechat
        notifications: false
virtual_channels:
  - id: virtual:briefing
    name: 每日简报
    trigger: { kind: daily, time: "21:00" }
    cc_to: ilink:a:peer
"#;

    #[test]
    fn saves_roles_routes_and_schedule_without_losing_other_fields() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("bridge.yaml");
        fs::write(&path, SAMPLE)?;
        let mut s = Settings::load(&path)?;
        s.config.model = "gpt-5.4".into();
        s.config.reasoning_effort = "high".into();
        s.config.wechat.group_prefix = "/ask".into();
        s.config.wechat.group_reply_to = "ilink:b:peer".into();
        s.config.wechat.prefer_group_sender = false;
        let briefing = s
            .config
            .virtual_channel_mut(bridge::model::VIRTUAL_BRIEFING)
            .unwrap();
        briefing.trigger = bridge::model::TriggerConfig::Daily {
            time: "18:30".into(),
        };
        briefing.cc_to = "ilink:b:peer".into();
        let ch = s.config.channel_mut("ilink:a:peer").unwrap();
        ch.session.base_instructions = "<bridge.protocol>\n\n<role.general>\n补充".into();
        s.save(None)?;

        let loaded = Config::load(&path)?;
        assert_eq!(loaded.model, "gpt-5.4");
        assert_eq!(loaded.reasoning_effort, "high");
        assert_eq!(loaded.wechat.group_prefix, "/ask");
        assert_eq!(loaded.wechat.group_reply_to, "ilink:b:peer");
        assert!(!loaded.wechat.prefer_group_sender);
        let saved_briefing = loaded
            .virtual_channel(bridge::model::VIRTUAL_BRIEFING)
            .unwrap();
        assert_eq!(
            saved_briefing.trigger,
            bridge::model::TriggerConfig::Daily {
                time: "18:30".into()
            }
        );
        assert_eq!(saved_briefing.cc_to, "ilink:b:peer");
        let saved = loaded.channel("ilink:a:peer").unwrap().1;
        assert_eq!(
            saved.session.base_instructions,
            "<bridge.protocol>\n\n<role.general>\n补充"
        );
        Ok(())
    }

    #[test]
    fn replies_can_switch_channels_without_changing_the_material_inbox() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("bridge.yaml");
        fs::write(&path, SAMPLE)?;
        let mut s = Settings::load(&path)?;
        let wx = s.config.channel_mut("wxid_a").unwrap();
        wx.session.enabled = true;
        wx.reply_to = "wecom:a".into();
        s.save(None)?;

        let loaded = Config::load(&path)?;
        let wx = loaded.channel("wxid_a").unwrap().1;
        assert_eq!(wx.merge_into, "ilink:a:peer");
        assert_eq!(wx.reply_to, "wecom:a");
        let route = loaded.route("wxid_a", "wxid_a", true)?;
        assert_eq!(route.session_id, "wxid_a");
        assert_eq!(route.reply_to, "wecom:a");
        Ok(())
    }

    #[test]
    fn rejects_invalid_routes_and_stale_edits() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("bridge.yaml");
        fs::write(&path, SAMPLE)?;
        let mut s = Settings::load(&path)?;
        s.config.channel_mut("ilink:a:peer").unwrap().reply_to = "ilink:b:peer".into();
        assert!(s.save(None).is_err());

        let mut s = Settings::load(&path)?;
        fs::write(&path, format!("{SAMPLE}\n# external edit\n"))?;
        s.config.model = "gpt-5.4".into();
        assert!(s.save(None).is_err());
        Ok(())
    }
}
