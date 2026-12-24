//! Resolve an input's owner and choose one destination for both progress and result.
use crate::config::{Config, SourceKind};
use anyhow::{Context, Result};

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Route {
    /// The main Bridge source, never the model's native session ID.
    pub source_id: String,
    /// Personal material sources and daily briefings have no direct reply.
    pub reply_to: String,
    pub kind: SourceKind,
}

pub fn resolve(config: &Config, source_id: &str, sender_id: &str, explicit: bool) -> Result<Route> {
    let source = config.source(source_id).context("消息入口未登记")?;
    let kind = source.kind();
    let session = if source.uses_codex() { source_id } else { "" };
    let (owner, target) = match kind {
        SourceKind::Personal if source.uses_codex() => match config.personal_reply_to(source) {
            Some(link) => (source_id, link.id.as_str()),
            None => ("", ""),
        },
        SourceKind::Personal => match config.source(&source.materials_to) {
            Some(link) if source.merges_materials() && link.uses_codex() => (link.id.as_str(), ""),
            _ => ("", ""),
        },
        SourceKind::WeChatGroup => {
            // Changing the reply destination must never move the conversation.
            let sender = if explicit && config.prefer_group_sender {
                config
                    .source(sender_id)
                    .and_then(|s| config.person_ilink(s))
                    .map(|link| link.id.as_str())
            } else {
                None
            };
            (
                session,
                sender.unwrap_or_else(|| config.group_target(source)),
            )
        }
        SourceKind::Briefing => (source_id, ""),
        _ => (session, source_id),
    };
    Ok(Route {
        source_id: owner.to_owned(),
        reply_to: target.to_owned(),
        kind,
    })
}
