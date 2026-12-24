use super::*;
use bridge::{config::Config, templates};
use std::{collections::BTreeMap, sync::LazyLock};

// Keep placeholders discoverable even after the editor has removed one.
struct DefaultPrompt {
    body: String,
    variables: String,
}

static DEFAULTS: LazyLock<BTreeMap<String, DefaultPrompt>> = LazyLock::new(|| {
    let defaults: BTreeMap<String, String> =
        serde_yaml_ng::from_str(templates::DEFAULTS).expect("内置模板格式错误");
    let token = regex::Regex::new(r"<([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)>").unwrap();
    defaults
        .into_iter()
        .map(|(key, body)| {
            let required = templates::required(&key);
            let mut optional = Vec::new();
            for field in token
                .captures_iter(&body)
                .map(|m| m.get(1).unwrap().as_str())
                .chain(templates::fields(&key).iter().copied())
            {
                if !required.contains(&field) && !optional.contains(&field) {
                    optional.push(field);
                }
            }
            let variables = [("必填", required), ("可选", optional.as_slice())]
                .into_iter()
                .filter(|(_, names)| !names.is_empty())
                .map(|(name, fields)| format!("{name}　<{}>", fields.join(">  <")))
                .collect::<Vec<_>>()
                .join("\n");
            (key, DefaultPrompt { body, variables })
        })
        .collect()
});

impl Panel {
    pub(super) fn prompt_default(&self, files: &Files) -> Option<String> {
        let key = &self.current()?.cells[1];
        if self.page != 4 {
            return DEFAULTS.get(key).map(|p| p.body.clone());
        }
        let cfg = Config::load(&files.config).ok()?;
        match key.as_str() {
            "role.private" => Some(cfg.private_instructions),
            "role.group" => Some(cfg.instructions),
            "role.general" => Some(cfg.general_instructions),
            _ => None,
        }
    }

    pub(super) fn prompt_matches(&self) -> Vec<(usize, usize)> {
        let term = self.search.trim().to_lowercase();
        let pages = if (1..=3).contains(&self.page) && !term.is_empty() {
            1..=3
        } else {
            self.page..=self.page
        };
        let mut found = vec![];
        for page in pages {
            for (index, entry) in self.data.page(page).iter().enumerate() {
                if term.is_empty()
                    || entry.cells.iter().any(|v| v.to_lowercase().contains(&term))
                    || entry.detail.to_lowercase().contains(&term)
                    || DEFAULTS
                        .get(&entry.cells[1])
                        .is_some_and(|p| p.variables.contains(&term))
                {
                    found.push((page, index));
                }
            }
        }
        found
    }

    pub(super) fn prompts(&self, ctx: &mut ViewContext<Self>) -> View {
        let dirty = self.draft.is_some() || self.config_dirty();
        let role = self.page == 4;
        let searching = !self.search.trim().is_empty();
        let visible = self.prompt_matches();
        let selected = visible
            .iter()
            .position(|&v| v == (self.page, self.selected));
        let mut ids = Vec::new();
        let mut items = Vec::new();
        for &(page, i) in &visible {
            let cells = &self.data.page(page)[i].cells;
            let title = if searching && !role {
                format!("{} · {}", PAGES[page], cells[0])
            } else {
                cells[0].clone()
            };
            ids.push((page, cells[1].clone()));
            items.push(DataItem::new(cells[1].clone(), &title));
        }
        let search = TextBox::new()
            .placeholder_text(if role {
                "搜索角色名称或正文"
            } else {
                "跨组搜索名称、正文或变量"
            })
            .automation_name("搜索")
            .text(&self.search)
            .is_enabled(!dirty)
            .on_text_changed(ctx.callback(Action::Search));
        let list = ListView::new()
            .items(items)
            .selected_index(selected)
            .grid_row(1)
            .is_enabled(!dirty)
            .automation_name(if role { "角色" } else { "模板" })
            .on_selection_changed(ctx.callback(move |v: Option<usize>| {
                let (page, key) = v.and_then(|i| ids.get(i)).cloned().unwrap_or_default();
                Action::Select(page, key)
            }));
        let count = if searching { "匹配" } else { "共" };
        let sidebar = Grid::new()
            .rows([AUTO, FILL, AUTO])
            .row_spacing(8.)
            .children((
                search,
                list,
                label(format!("{count} {} 项", visible.len())).grid_row(2),
            ));
        let focus: View = if let Some(entry) = self.current() {
            let key = entry.cells[1].clone();
            let body = self.draft.as_deref().unwrap_or(&entry.detail);
            let mut heading = vec![View::from(
                title(&entry.cells[0]).text_wrapping(TextWrapping::Wrap),
            )];
            if self.page == 2
                && let Some(editor) = &self.editor
            {
                heading.push(
                    CheckBox::new()
                        .grid_column(1)
                        .content("全局省略空 JSON 字段".to_owned())
                        .is_checked(editor.omit_empty_json())
                        .is_enabled(!dirty)
                        .on_click(ctx.message(Action::ToggleJson))
                        .tooltip(
                            "全局设置，点击即保存。省略空字段、空数组和空对象，保留 0 和 false。",
                        ),
                );
            }
            let usage = match key.as_str() {
                "private_request" => "收到指令时，提交本条请求和用户预先发送的资料。",
                "group_request" => "提交群聊中的明确请求及此前积累的群聊记录。",
                "idle_request" => "群聊静默后，提交尚未处理的群聊记录。",
                "base_instructions" => "来源与会话通过 <session.base_instructions> 引用此模板。",
                "file" => "显示名来自消息卡片，路径指向本地文件。",
                _ if role => "应用于选用此角色的会话。恢复默认将取回原配置中的角色正文。",
                _ if self.page == 2 => "发给模型",
                _ => "发给用户",
            };
            let mut details = vec![description(format!("{usage}　·　{key}"))
                .is_text_selection_enabled(true)
                .tooltip(if key == "private_request" {
                    "<request.content> 只含本条请求的内容项。引用和待交资料单独传入。数组括号、逗号和 JSON 转义由程序处理。"
                } else {
                    "正文使用实际换行。保存前可撤销本次修改。"
                })];
            if let Some(default) = DEFAULTS.get(&key)
                && !default.variables.is_empty()
            {
                details.push(
                    label(&default.variables)
                        .text_wrapping(TextWrapping::Wrap)
                        .is_text_selection_enabled(true)
                        .tooltip("每个必填变量须出现一次。JSON 行中的变量无需加引号。"),
                );
            }
            let mut field = TextBox::new()
                .accepts_return(true)
                .text_wrapping(TextWrapping::Wrap)
                .horizontal_alignment(HorizontalAlignment::Stretch)
                .vertical_alignment(VerticalAlignment::Stretch)
                .automation_name(&entry.cells[0])
                .grid_row(2)
                .is_read_only(self.editor.is_none())
                .text(body);
            if self.editor.is_some() {
                field = field.on_text_changed(ctx.callback(move |s| Action::Edit(key.clone(), s)));
            }
            Grid::new()
                .rows([AUTO, AUTO, FILL])
                .row_spacing(8.)
                .children((
                    Grid::new()
                        .columns([FILL, AUTO])
                        .column_spacing(8.)
                        .children(heading),
                    StackPanel::new().grid_row(1).spacing(4.).children(details),
                    field,
                ))
                .into()
        } else {
            label("没有匹配项").into()
        };

        Grid::new()
            .columns([GridLength::Pixel(270.), FILL])
            .column_spacing(18.)
            .children((sidebar, Border::new().grid_column(1).content(focus)))
            .into()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn search_covers_other_groups_and_omitted_optional_fields() {
        let mut panel = Panel {
            page: 1,
            ..Default::default()
        };
        panel.data.groups[1].push(Row {
            cells: vec!["私聊请求".into(), "private_request".into(), String::new()],
            detail: "<request.content>\n<session.pending_materials>".into(),
        });
        assert!(panel.prompt_matches().is_empty());
        panel.search = "REQUEST.TIME".into();
        assert_eq!(panel.prompt_matches(), vec![(2, 0)]);
        panel.page = 4;
        assert!(panel.prompt_matches().is_empty());
    }

    #[test]
    fn variable_guide_uses_required_fields_once() {
        let vars = &DEFAULTS["file"].variables;
        assert!(vars.contains("必填　<file.path>"));
        assert_eq!(vars.matches("<file.path>").count(), 1);
        assert!(vars.contains("可选　<file.display_name>"));
        assert!(vars.contains("<file.name>"));
    }
}
