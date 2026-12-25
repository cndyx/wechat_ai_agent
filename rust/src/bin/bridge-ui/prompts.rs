//! Prompt template and role editor with clickable variable chips and live sample preview.
use super::*;
use bridge::{
    model::Roles,
    prompt,
    templates::{Catalog, MESSAGE_SPLIT, OMIT_EMPTY_JSON, TemplateSpec, Templates},
};

fn spec_matches(spec: &TemplateSpec, term: &str) -> bool {
    let catalog = Catalog::global();
    spec.title.to_lowercase().contains(term)
        || spec.key.to_lowercase().contains(term)
        || spec.usage.to_lowercase().contains(term)
        || spec
            .all_vars()
            .chain(spec.supports_split().then_some(MESSAGE_SPLIT))
            .any(|var| {
                var.to_lowercase().contains(term)
                    || catalog.var(var).is_some_and(|meta| {
                        meta.label.to_lowercase().contains(term)
                            || meta.desc.to_lowercase().contains(term)
                    })
            })
}

fn var_chip(
    template_key: &str,
    var: &str,
    required: bool,
    present: bool,
    writable: bool,
    ctx: &ViewContext<Panel>,
) -> View {
    let catalog = Catalog::global();
    let (label_text, desc) = match catalog.var(var) {
        Some(meta) => (meta.label.as_str(), meta.desc.as_str()),
        None => (var, ""),
    };
    let status = if required && !present {
        "（当前正文缺少此必填变量）"
    } else if present {
        "（已在正文中）"
    } else {
        "（点击插入到正文末尾）"
    };
    let caption = if required && !present {
        format!("⚠ {label_text}")
    } else if present {
        format!("✓ {label_text}")
    } else {
        format!("+ {label_text}")
    };
    let tip = if desc.is_empty() {
        format!("<{var}>{status}")
    } else {
        format!("<{var}> · {desc}{status}")
    };
    let token = format!("<{var}>");
    let key = template_key.to_owned();
    let mut btn = Button::new()
        .content(caption)
        .padding(Thickness::new(8., 3., 8., 3.))
        .style(if required && !present {
            ButtonStyle::Accent
        } else {
            ButtonStyle::Subtle
        })
        .is_enabled(writable)
        .automation_name(format!("插入变量 {label_text} {token}"));
    if writable {
        btn = btn.on_click(ctx.message(Action::InsertVar(key, token)));
    }
    btn.tooltip(tip)
}

fn var_row(
    heading: &str,
    template_key: &str,
    vars: &[String],
    required: bool,
    body: &str,
    writable: bool,
    ctx: &ViewContext<Panel>,
) -> View {
    let mut items: Vec<View> = Vec::with_capacity(vars.len() + 1);
    items.push(
        description(format!("{heading}："))
            .vertical_alignment(VerticalAlignment::Center)
            .into(),
    );
    for var in vars {
        let present = body.contains(&format!("<{var}>"));
        items.push(var_chip(
            template_key,
            var,
            required,
            present,
            writable,
            ctx,
        ));
    }
    ScrollViewer::new()
        .horizontal_scroll_bar_visibility(ScrollBarVisibility::Auto)
        .vertical_scroll_bar_visibility(ScrollBarVisibility::Hidden)
        .content(
            StackPanel::new()
                .orientation(Orientation::Horizontal)
                .spacing(6.)
                .children(items),
        )
        .into()
}

impl Panel {
    pub(super) fn template_body(&self, key: &str) -> String {
        if let Some(templates) = &self.templates
            && let Some(body) = templates.body(key)
        {
            return body.to_owned();
        }
        Catalog::global()
            .get(key)
            .map(|spec| spec.body.clone())
            .unwrap_or_default()
    }

    pub(super) fn role_entries(&self) -> Vec<(String, String)> {
        let mut entries = self
            .config
            .as_ref()
            .map(|cfg| cfg.roles.all_entries())
            .unwrap_or_else(|| {
                Roles::ENTRIES
                    .iter()
                    .map(|(t, k)| ((*t).to_owned(), (*k).to_owned()))
                    .collect()
            });
        if let Some(pending) = &self.pending_role
            && !entries.iter().any(|(_, k)| k == pending)
        {
            let title = pending
                .strip_prefix("role.")
                .unwrap_or(pending)
                .to_owned();
            entries.push((title, pending.clone()));
        }
        entries
    }

    pub(super) fn current_prompt(&self) -> Option<(String, String, String)> {
        let key = self.selected_id()?;
        if (1..=3).contains(&self.page) {
            let spec = Catalog::global().get(key)?;
            if spec.group.index() + 1 != self.page {
                return None;
            }
            return Some((spec.title.clone(), spec.key.clone(), self.template_body(key)));
        }
        if self.page == 4 {
            let (title, role_key) = self
                .role_entries()
                .into_iter()
                .find(|(_, k)| k == key)?;
            let body = self
                .config
                .as_ref()
                .and_then(|cfg| cfg.roles.get(&role_key))
                .unwrap_or_default()
                .to_owned();
            return Some((title, role_key, body));
        }
        None
    }

    pub(super) fn prompt_default(&self, files: &Files) -> Option<String> {
        let (_, key, _) = self.current_prompt()?;
        if self.page != 4 {
            return Catalog::global().get(&key).map(|spec| spec.body.clone());
        }
        let cfg = Config::load(&files.config).ok()?;
        Some(cfg.roles.get(&key).unwrap_or_default().to_owned())
    }

    pub(super) fn prompt_live_preview(&self, key: &str, body: &str) -> String {
        let mut overrides = self
            .config
            .as_ref()
            .map(|cfg| cfg.templates.clone())
            .unwrap_or_default();
        if let Some(editor) = &self.editor {
            overrides.insert(
                OMIT_EMPTY_JSON.into(),
                editor.omit_empty_json().to_string(),
            );
        }
        overrides.insert(key.to_owned(), body.to_owned());
        match Templates::new(&overrides).and_then(|t| prompt::preview_sample(key, &t)) {
            Ok(rendered) if rendered.is_empty() => "（当前样例渲染结果为空）".into(),
            Ok(rendered) => rendered,
            Err(err) => format!("⚠️ {err:#}"),
        }
    }

    pub(super) fn prompt_matches(&self) -> Vec<(usize, String)> {
        let term = self.search.trim().to_lowercase();
        let mut found = Vec::new();
        if self.page == 4 {
            for (title, key) in self.role_entries() {
                let body = self
                    .config
                    .as_ref()
                    .and_then(|cfg| cfg.roles.get(&key))
                    .unwrap_or_default();
                if term.is_empty()
                    || title.to_lowercase().contains(&term)
                    || key.to_lowercase().contains(&term)
                    || body.to_lowercase().contains(&term)
                {
                    found.push((4, key));
                }
            }
            return found;
        }
        if !(1..=3).contains(&self.page) {
            return found;
        }
        let pages = if !term.is_empty() {
            1..=3
        } else {
            self.page..=self.page
        };
        let catalog = Catalog::global();
        for page in pages {
            for spec in catalog.templates.iter().filter(|s| s.group.index() + 1 == page) {
                let body = self.template_body(&spec.key);
                if term.is_empty()
                    || body.to_lowercase().contains(&term)
                    || spec_matches(spec, &term)
                {
                    found.push((page, spec.key.clone()));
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
            .position(|(p, k)| *p == self.page && k == &self.selected);
        let catalog = Catalog::global();
        let mut ids = Vec::new();
        let mut items = Vec::new();
        let role_entries = if role { self.role_entries() } else { Vec::new() };
        for (page, key) in &visible {
            let title_text = if *page == 4 {
                role_entries
                    .iter()
                    .find(|(_, k)| k == key)
                    .map(|(t, _)| t.clone())
                    .unwrap_or_else(|| key.clone())
            } else {
                catalog
                    .get(key)
                    .map(|s| s.title.clone())
                    .unwrap_or_else(|| key.clone())
            };
            let title = if searching && !role {
                format!("{} · {title_text}", PAGES[*page])
            } else {
                title_text
            };
            ids.push((*page, key.clone()));
            items.push(DataItem::new(key.clone(), &title));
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
        let top_bar: View = if role {
            let add = Button::new()
                .content(SymbolIcon::new().symbol(Symbol::Add))
                .width(32.)
                .height(32.)
                .padding(0.)
                .automation_name("新增预设角色")
                .is_enabled(self.editor.is_some() && !dirty)
                .on_click(ctx.message(Action::AddRole))
                .tooltip("新增自定义预设角色");
            pages::search_add_row(search, add).into()
        } else {
            search.into()
        };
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
                top_bar,
                list,
                label(format!("{count} {} 项", visible.len())).grid_row(2),
            ));
        let focus: View = if let Some((entry_title, key, saved_body)) = self.current_prompt() {
            let body = self.draft.as_deref().unwrap_or(&saved_body);
            let spec = Catalog::global().get(&key);
            let writable = self.editor.is_some();

            let mut actions_right: Vec<View> = Vec::new();
            if self.page == 2
                && let Some(editor) = &self.editor
            {
                actions_right.push(
                    CheckBox::new()
                        .content("全局省略空 JSON 字段".to_owned())
                        .is_checked(editor.omit_empty_json())
                        .is_enabled(!dirty)
                        .on_click(ctx.message(Action::ToggleJson))
                        .tooltip(
                            "全局设置，点击即保存。省略空字段、空数组和空对象，保留 0 和 false。",
                        ),
                );
            }
            if !role {
                actions_right.push(
                    action(
                        if self.preview { "收起预览" } else { "预览样例" },
                        ctx,
                        Action::Preview,
                    )
                    .style(ButtonStyle::Subtle)
                    .into(),
                );
            } else if !Roles::is_builtin(&key) {
                actions_right.push(
                    icon_button(
                        Symbol::Delete,
                        "删除预设角色",
                        ctx,
                        Action::DeleteRole(key.clone()),
                    )
                    .is_enabled(writable && !dirty)
                    .tooltip("删除此自定义预设角色"),
                );
            }
            let heading = Grid::new().columns([FILL, AUTO]).column_spacing(8.).children((
                title(&entry_title).text_wrapping(TextWrapping::Wrap),
                StackPanel::new()
                    .grid_column(1)
                    .orientation(Orientation::Horizontal)
                    .spacing(8.)
                    .vertical_alignment(VerticalAlignment::Center)
                    .children(actions_right),
            ));

            let usage = if let Some(spec) = spec {
                spec.usage.as_str()
            } else {
                "在「联系人与会话」的新对话基础指令词中通过 <role.名称> 直接引用（例如 <role.private> 或自定义角色标签）。"
            };
            let mut details: Vec<View> = vec![
                description(format!("{usage}　·　{key}"))
                    .is_text_selection_enabled(true)
                    .tooltip("正文使用实际换行；JSON 行中的变量无需加引号。保存前可撤销本次修改。"),
            ];
            if let Some(spec) = spec {
                if !spec.required.is_empty() {
                    details.push(var_row(
                        "必填",
                        &key,
                        &spec.required,
                        true,
                        body,
                        writable,
                        ctx,
                    ));
                }
                let mut optional = spec.optional.clone();
                if spec.supports_split() {
                    optional.push(MESSAGE_SPLIT.into());
                }
                if !optional.is_empty() {
                    details.push(var_row(
                        "可选",
                        &key,
                        &optional,
                        false,
                        body,
                        writable,
                        ctx,
                    ));
                }
            }

            let mut field = TextBox::new()
                .accepts_return(true)
                .text_wrapping(TextWrapping::Wrap)
                .horizontal_alignment(HorizontalAlignment::Stretch)
                .vertical_alignment(VerticalAlignment::Stretch)
                .automation_name(&entry_title)
                .grid_row(2)
                .is_read_only(!writable)
                .text(pages::to_winui_text(body));
            if writable {
                let edit_key = key.clone();
                field = field.on_text_changed(ctx.callback(move |s| Action::Edit(edit_key.clone(), s)));
            }

            if self.preview && !role {
                let rendered = self.prompt_live_preview(&key, body);
                let preview_box = Grid::new()
                    .grid_row(3)
                    .rows([AUTO, FILL])
                    .row_spacing(4.)
                    .children((
                        description("实时样例预览（使用内置样例消息渲染）"),
                        TextBox::new()
                            .grid_row(1)
                            .accepts_return(true)
                            .text_wrapping(TextWrapping::Wrap)
                            .horizontal_alignment(HorizontalAlignment::Stretch)
                            .vertical_alignment(VerticalAlignment::Stretch)
                            .is_read_only(true)
                            .automation_name("样例预览")
                            .text(pages::to_winui_text(&rendered)),
                    ));
                Grid::new()
                    .rows([AUTO, AUTO, FILL, GridLength::Pixel(160.)])
                    .row_spacing(8.)
                    .children((
                        heading,
                        StackPanel::new().grid_row(1).spacing(4.).children(details),
                        field,
                        preview_box,
                    ))
                    .into()
            } else {
                Grid::new()
                    .rows([AUTO, AUTO, FILL])
                    .row_spacing(8.)
                    .children((
                        heading,
                        StackPanel::new().grid_row(1).spacing(4.).children(details),
                        field,
                    ))
                    .into()
            }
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
    fn search_covers_other_groups_english_vars_and_chinese_labels() {
        let mut panel = Panel {
            page: 1,
            ..Default::default()
        };
        panel.search = "MESSAGE.TIME".into();
        let hits = panel.prompt_matches();
        assert!(hits.contains(&(2, "private_request".into())), "{hits:?}");
        panel.search = "发送时间".into();
        let hits = panel.prompt_matches();
        assert!(hits.contains(&(2, "private_request".into())), "{hits:?}");
        panel.page = 4;
        assert!(panel.prompt_matches().is_empty());
    }

    #[test]
    fn catalog_variable_metadata_has_required_and_optional_entries() {
        let catalog = Catalog::global();
        let file = catalog.get("file").unwrap();
        assert_eq!(file.required, ["file.path"]);
        assert!(file.optional.iter().any(|v| v == "file.display_name"));
        assert!(file.optional.iter().any(|v| v == "file.name"));
        assert_eq!(catalog.var("file.path").unwrap().label, "本地路径");
    }

    #[test]
    fn live_preview_reflects_edits_and_reports_validation_errors() {
        let panel = Panel::default();
        let ok = panel.prompt_live_preview("private_reply", "【回复】<content>");
        assert!(ok.starts_with("【回复】"), "{ok}");
        let err = panel.prompt_live_preview("private_reply", "缺少正文");
        assert!(err.starts_with("⚠️ "), "{err}");
    }
}
