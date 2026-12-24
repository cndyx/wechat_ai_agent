//! Shared display data. Building the view never starts the relay.
use crate::{
    config::{Config, Source, SourceKind},
    routing::resolve,
    state::State,
    templates::Templates,
};
use anyhow::Result;
use std::path::Path;

pub const GROUPS: [&str; 3] = ["对话", "提示词", "菜单"];

pub struct Row {
    pub cells: Vec<String>,
    pub detail: String,
}

#[derive(Default)]
pub struct View {
    pub summary: String,
    pub rows: Vec<Row>,
    pub groups: [Vec<Row>; 3],
    pub hint: String,
    pub roles: Vec<Row>,
}

impl View {
    pub fn load(path: &Path, templates: Option<&Path>) -> Result<Self> {
        let cfg = Config::load_with_templates(path, templates)?;
        let state = State::load(&cfg)?;
        Self::build(&cfg, &state)
    }

    pub fn build(cfg: &Config, state: &State) -> Result<Self> {
        let templates = Templates::from_config(cfg)?;
        let backend = cfg.backend_name();
        let mut rows = Vec::new();
        for source in &cfg.sources {
            let route = resolve(cfg, &source.id, "", false)?;
            let owner = cfg.source(&route.source_id);
            let native = state.bindings.get(&route.source_id);
            let display = match route.kind {
                SourceKind::Personal if !source.uses_codex() && source.materials_to.is_empty() => {
                    "尚未绑定".into()
                }
                SourceKind::Personal if owner.is_none() => "未接入 Codex".into(),
                SourceKind::Personal if !source.uses_codex() => format!("转入 {}", route.source_id),
                SourceKind::Briefing => {
                    format!("接收组 · {} 人", cfg.daily_briefing.recipients.len())
                }
                _ => route.reply_to.clone(),
            };
            let native = match (owner, native) {
                (_, Some(id)) => id.as_str(),
                (None, None) => "—",
                _ => "首次执行时创建",
            };
            let role = owner.map(Source::role_name).unwrap_or_else(|| "—".into());
            let address = match route.kind {
                SourceKind::Personal if !source.uses_codex() => format!("资料{display}"),
                SourceKind::Briefing => {
                    format!("简报接收组　{}", cfg.daily_briefing.recipients.join("、"))
                }
                SourceKind::WeChatGroup if cfg.prefer_group_sender => {
                    format!("回复到　优先发言人绑定的 iLink，默认出口 {display}")
                }
                _ => format!("回复到　{display}"),
            };
            let prompt = match owner {
                Some(owner) => templates.base(cfg, owner)?,
                None => "未接入 Codex 会话。".to_string(),
            };
            let detail = format!(
                "{} · {}　{}\n{address}\n{backend} 会话　{native}\n\n{prompt}",
                source.label,
                route.kind.channel_name(),
                source.id
            );
            rows.push(Row {
                cells: vec![
                    source.label.clone(),
                    source.id.clone(),
                    display,
                    role,
                    native.into(),
                ],
                detail,
            });
        }
        let tokens = regex::Regex::new(r"<[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*>")?;
        let mut groups: [Vec<Row>; 3] = Default::default();
        for (group, title, key, body) in templates.catalog() {
            let Some(index) = GROUPS.iter().position(|&name| name == group) else {
                anyhow::bail!("模板分组无效 · {key}");
            };
            let mut variables = Vec::new();
            for token in tokens.find_iter(body) {
                if !variables.contains(&token.as_str()) {
                    variables.push(token.as_str());
                }
            }
            groups[index].push(Row {
                cells: vec![title.into(), key.into(), variables.join("  ")],
                detail: body.into(),
            });
        }
        Ok(Self {
            summary: format!(
                "{backend}　·　{} 个入口　·　{} 个已绑定会话　·　{} 个模板",
                rows.len(),
                state.bindings.len(),
                templates.len()
            ),
            rows,
            groups,
            roles: [
                ("公司私聊", "role.private", &cfg.private_instructions),
                ("群聊", "role.group", &cfg.instructions),
                ("通用助手", "role.general", &cfg.general_instructions),
            ]
            .into_iter()
            .map(|(title, key, body)| Row {
                cells: vec![title.into(), key.into(), String::new()],
                detail: body.clone(),
            })
            .collect(),
            hint: "请选择一行查看内容。若没有来源，可在配置中添加后刷新。".into(),
        })
    }

    pub fn page(&self, page: usize) -> &[Row] {
        match page {
            0 => &self.rows,
            1..=3 => &self.groups[page - 1],
            4 => &self.roles,
            _ => &[],
        }
    }

    pub fn selection(&self, page: usize, previous_id: &str) -> Option<usize> {
        self.page(page)
            .iter()
            .position(|r| r.cells[1] == previous_id)
            .or_else(|| (!self.page(page).is_empty()).then_some(0))
    }

    pub fn preview(&self, page: usize, selected: usize) -> &str {
        self.page(page)
            .get(selected)
            .map_or(&self.hint, |row| &row.detail)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn material_source_follows_its_owner_and_group_keeps_its_own_session() {
        let view = View::load(Path::new("../tests/fixtures/v1.1/sample.yaml"), None).unwrap();
        assert_eq!(view.rows.len(), 4);
        assert_eq!(view.rows[0].cells[4], "thread-demo");
        assert_eq!(view.rows[0].cells[4], view.rows[1].cells[4]);
        assert_eq!(view.rows[3].cells[4], "首次执行时创建");
        assert!(view.preview(0, 0).contains("资料转入 ilink:demo:peer"));
        assert!(view.preview(0, 3).contains("wecom:fixture_ops"));
        assert_eq!(
            view.preview(0, 0).split_once("\n\n").unwrap().1,
            view.preview(0, 1).split_once("\n\n").unwrap().1
        );
        assert!(view.summary.contains("1 个已绑定会话"));
        assert_eq!(view.selection(0, "wecom:peer"), Some(2));
        assert_eq!(view.selection(0, "removed"), Some(0));
    }

    #[test]
    fn optional_template_file_replaces_old_settings_in_memory() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let path = temp.path().join("sample.yaml");
        let templates = temp.path().join("templates.yaml");
        let text = format!(
            "{}\nadded_prompts:\n  old_message: obsolete\n",
            include_str!("../../tests/fixtures/v1.1/sample.yaml")
        );
        std::fs::write(&path, &text)?;
        std::fs::write(&templates, "base_instructions: '模板预览 <session.info>'\n")?;
        assert!(View::load(&path, None).is_err());
        let view = View::load(&path, Some(&templates))?;
        assert!(view.preview(0, 0).contains("模板预览"));
        let row = view.selection(2, "base_instructions").unwrap();
        assert_eq!(view.preview(2, row), "模板预览 <session.info>");
        assert_eq!(view.page(2)[row].cells[2], "<session.info>");
        assert_eq!(std::fs::read_to_string(path)?, text);
        Ok(())
    }

    #[test]
    fn empty_config_has_a_clear_hint() {
        let cfg = Config::parse(
            "account: offline\npersonal_wechat_send: false\nsources: []",
            Path::new("."),
        )
        .unwrap();
        let view = View::build(&cfg, &State::default()).unwrap();
        assert_eq!(view.selection(0, ""), None);
        assert!(view.preview(0, 0).contains("没有来源"));
    }
}
