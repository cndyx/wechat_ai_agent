//! Contacts share one row across their channels.
use super::*;

const AVATAR_SIZE: f64 = 36.;

fn directory_item(key: String, name: &str, subtitle: &str, image: View) -> DataItem {
    let text = StackPanel::new().grid_column(1).spacing(2.).children((
        label(name)
            .font_weight(FontWeight::SEMI_BOLD)
            .text_wrapping(TextWrapping::Wrap),
        description(subtitle),
    ));
    DataItem::new(key, name).content(
        Grid::new()
            .columns([AUTO, FILL])
            .column_spacing(10.)
            .margin(Thickness::new(0., 4., 0., 4.))
            .children((image, text)),
    )
}

fn symbol_image(symbol: Symbol) -> View {
    SymbolIcon::new()
        .symbol(symbol)
        .width(AVATAR_SIZE)
        .height(AVATAR_SIZE)
        .into()
}

pub(super) fn portrait(image: Option<&EncodedImage>, name: &str, size: f64) -> View {
    if let Some(image) = image {
        return Border::new()
            .width(size)
            .height(size)
            .corner_radius(size / 2.)
            .content(
                Image::new()
                    .source_data(image.clone())
                    .stretch(Stretch::UniformToFill),
            )
            .into();
    }
    PersonPicture::new()
        .display_name(name)
        .initials(name.chars().take(1).collect::<String>())
        .width(size)
        .height(size)
        .into()
}

impl Panel {
    pub(super) fn load_avatars(&mut self) {
        if let (Some(rt), Some(cfg)) = (&self.runtime, &self.config) {
            self.avatars = avatars::load(&rt.python, cfg);
        }
    }

    pub(super) fn selected_id(&self) -> Option<&str> {
        (!self.selected.is_empty()).then_some(self.selected.as_str())
    }

    pub(super) fn visible_channels(&self) -> Vec<String> {
        let Some(cfg) = self.settings.as_ref().map(|s| &s.config).or(self.config.as_ref()) else {
            return Vec::new();
        };
        let term = self.search.trim().to_lowercase();
        let mut ids = Vec::new();
        for contact in &cfg.contacts {
            if contact.channels.is_empty() {
                if term.is_empty()
                    || contact.name.to_lowercase().contains(&term)
                    || contact.id.to_lowercase().contains(&term)
                {
                    ids.push(contact.id.clone());
                }
                continue;
            }
            for ch in &contact.channels {
                if term.is_empty() || self.channel_matches(contact, ch, cfg, &term) {
                    ids.push(ch.id.clone());
                }
            }
        }
        ids
    }

    fn channel_matches(&self, contact: &Contact, ch: &Channel, cfg: &Config, term: &str) -> bool {
        let route = ch.route(contact, cfg, "", false);
        let owner = cfg.channel(&route.session_id);
        let role = owner
            .map(|(c, o)| {
                o.session.role_summary(if c.is_group() {
                    bridge::model::SessionKind::Group
                } else {
                    bridge::model::SessionKind::Private
                })
            })
            .unwrap_or_default();
        let native = self
            .bindings
            .get(&route.session_id)
            .map(String::as_str)
            .unwrap_or_default();
        [
            contact.name.as_str(),
            ch.id.as_str(),
            ch.merge_into.as_str(),
            route.session_id.as_str(),
            route.reply_to.as_str(),
            role.as_str(),
            native,
        ]
        .iter()
        .any(|s| s.to_lowercase().contains(term))
    }

    pub(super) fn source_selection(&self) -> String {
        let visible = self.visible_channels();
        let term = self.search.trim();
        if !term.is_empty()
            && let Some(id) = visible.iter().find(|id| id.eq_ignore_ascii_case(term))
        {
            return id.clone();
        }
        if visible.iter().any(|id| id == &self.selected) {
            return self.selected.clone();
        }
        visible.into_iter().next().unwrap_or_default()
    }

    pub(super) fn directory(&self, ctx: &ViewContext<Self>) -> Grid {
        let cfg = &self.settings.as_ref().unwrap().config;
        let dirty = self.config_dirty();
        let visible = self.visible_channels();
        let visible_ids: std::collections::HashSet<&str> =
            visible.iter().map(String::as_str).collect();
        let current_id = self.selected_id().unwrap_or_default();
        let mut items = Vec::new();
        let mut ids = Vec::new();
        let mut selected = None;
        for contact in &cfg.contacts {
            let (selected_key, subtitle) = if contact.channels.is_empty() {
                if !visible_ids.contains(contact.id.as_str()) {
                    continue;
                }
                if current_id == contact.id {
                    selected = Some(items.len());
                }
                (contact.id.clone(), "待接入".to_owned())
            } else {
                let Some(hit) = contact
                    .channels
                    .iter()
                    .find(|c| visible_ids.contains(c.id.as_str()))
                else {
                    continue;
                };
                let target_id = if contact.channel(current_id).is_some() {
                    selected = Some(items.len());
                    current_id.to_owned()
                } else {
                    hit.id.clone()
                };
                let mut names = Vec::new();
                for ch in &contact.channels {
                    let label = ch.platform.chat_name(contact.is_group());
                    if !names.contains(&label) {
                        names.push(label);
                    }
                }
                (target_id, names.join(" · "))
            };
            ids.push(selected_key);
            let image = contact
                .channels
                .iter()
                .find_map(|c| self.avatars.get(&c.id));
            let avatar = if contact.is_group() && image.is_none() {
                symbol_image(Symbol::People)
            } else {
                portrait(image, &contact.name, AVATAR_SIZE)
            };
            let key = contact
                .channels
                .first()
                .map(|c| c.id.clone())
                .unwrap_or_else(|| contact.id.clone());
            items.push(directory_item(key, &contact.name, &subtitle, avatar));
        }
        let count = if self.search.trim().is_empty() {
            let groups = cfg.contacts.iter().filter(|c| c.is_group()).count();
            let people = cfg.contacts.len() - groups;
            format!("{people} 人 · {groups} 个群")
        } else {
            format!("匹配 {} 项", items.len())
        };
        let list = ListView::new()
            .grid_row(1)
            .items(items)
            .selected_index(selected)
            .is_enabled(!dirty)
            .automation_name("联系人与会话")
            .on_selection_changed(ctx.callback(move |v: Option<usize>| {
                Action::Select(0, v.and_then(|i| ids.get(i)).cloned().unwrap_or_default())
            }));
        let search = TextBox::new()
            .automation_name("搜索联系人")
            .placeholder_text("搜索联系人、角色或 ID")
            .text(&self.search)
            .is_enabled(!dirty)
            .on_text_changed(ctx.callback(Action::Search));
        let add = Button::new()
            .content(SymbolIcon::new().symbol(Symbol::Add))
            .width(32.)
            .height(32.)
            .padding(0.)
            .automation_name("新增联系人或群聊")
            .is_enabled(self.writable() && !dirty && !self.enrollment.active())
            .menu(Menu::new(
                [
                    MenuItem::item("person", "新增个人联系人"),
                    MenuItem::item("group", "新增群聊"),
                ],
                ctx.callback(|key: Key| match key.as_str() {
                    Some("person") => Action::AddContact(bridge::model::ContactKind::Person),
                    Some("group") => Action::AddContact(bridge::model::ContactKind::Group),
                    _ => Action::Ignore,
                }),
            ))
            .tooltip("新增联系人或群聊");
        Grid::new()
            .rows([AUTO, FILL, AUTO])
            .row_spacing(9.)
            .children((
                pages::search_add_row(search, add),
                list,
                description(count).grid_row(2),
            ))
    }

    pub(super) fn channel_header(&self, ctx: &ViewContext<Self>) -> View {
        let current_id = self.selected_id().unwrap_or_default();
        let heading = |name: &str| title(name).font_size(24.).text_wrapping(TextWrapping::Wrap);
        let contact = self.contact();
        let channels = &contact.channels;
        let editing = self.editing_name;
        let header: View = if editing {
            let id = contact.id.clone();
            Grid::new()
                .columns([FILL, AUTO])
                .column_spacing(4.)
                .children((
                    TextBox::new()
                        .text(&contact.name)
                        .element_ref(&self.name_input)
                        .automation_name("编辑名称")
                        .on_text_changed(ctx.callback(move |s: Rc<str>| {
                            Action::Change(Field::Label(id.clone()), s.to_string())
                        })),
                    icon_button(Symbol::Accept, "完成编辑", ctx, Action::EditName)
                        .grid_column(1)
                        .tooltip("完成编辑，保存后生效"),
                ))
                .into()
        } else {
            Grid::new()
                .columns([FILL, AUTO])
                .column_spacing(4.)
                .horizontal_alignment(HorizontalAlignment::Left)
                .children((
                    heading(&contact.name),
                    icon_button(Symbol::Edit, "编辑名称", ctx, Action::EditName)
                        .grid_column(1)
                        .is_enabled(
                            self.writable()
                                && self.enrollment.pending.is_none()
                                && !self.enrollment.active()
                                && self.settings.as_ref().unwrap().channel_change.is_none(),
                        )
                        .tooltip("编辑名称"),
                ))
                .into()
        };
        if contact.is_group() && channels.len() == 1 {
            return Grid::new()
                .columns([FILL, AUTO])
                .children((
                    header,
                    label(contact.channel_title(current_id)).grid_column(1),
                ))
                .into();
        }
        let mut names = channels
            .iter()
            .map(|c| contact.channel_title(&c.id))
            .collect::<Vec<_>>();
        let mut actions = channels
            .iter()
            .map(|c| enroll::Event::Select(c.id.clone()))
            .collect::<Vec<_>>();
        let mut selected = channels
            .iter()
            .position(|c| c.id == current_id)
            .unwrap_or(0);
        for (index, pending) in self.pending_for_contact() {
            if self.enrollment.pending == Some(index) {
                selected = names.len();
            }
            let kind = pending.platform;
            let status = if matches!(
                &self.settings.as_ref().unwrap().channel_change,
                Some(settings::ChannelChange::Add { pending, .. }) if *pending == index
            ) {
                "待保存"
            } else if kind == Platform::ILink {
                "未接入"
            } else {
                "未绑定"
            };
            names.push(format!(
                "{} · {status}",
                kind.chat_name(contact.is_group())
            ));
            actions.push(enroll::Event::Pending(index));
        }
        let dirty = self.config_dirty() && !self.pending_only();
        let picker = ComboBox::new()
            .min_width(186.)
            .items_source(names)
            .selected_index((!actions.is_empty()).then_some(selected))
            .automation_name("当前渠道")
            .is_enabled(!dirty && !editing)
            .on_selection_changed(ctx.callback(move |v: Option<usize>| match v {
                Some(i) if i != selected && i < actions.len() => Action::Link(actions[i].clone()),
                _ => Action::Ignore,
            }));
        let tools: View = if contact.is_group() && !channels.is_empty() {
            picker.into()
        } else if contact.is_group() {
            let can = !editing && self.writable() && !self.enrollment.active();
            row()
                .children((
                    icon_button(
                        Symbol::Delete,
                        "删除群聊草稿",
                        ctx,
                        Action::Link(enroll::Event::Delete),
                    )
                    .is_enabled(can)
                    .tooltip("删除群聊草稿"),
                    picker,
                ))
                .into()
        } else {
            let can = !editing && self.writable() && !self.enrollment.active() && !dirty;
            row()
                .children((
                    Button::new()
                        .content(SymbolIcon::new().symbol(Symbol::Add))
                        .style(ButtonStyle::Subtle)
                        .automation_name("新增渠道")
                        .is_enabled(can)
                        .menu(Menu::new(
                            [
                                MenuItem::item("ilink", Platform::ILink.chat_name(false)),
                                MenuItem::item("wechat", Platform::WeChat.chat_name(false)),
                            ],
                            ctx.callback(|key: Key| match key.as_str() {
                                Some("ilink") => Action::Link(enroll::Event::Add(Platform::ILink)),
                                Some("wechat") => {
                                    Action::Link(enroll::Event::Add(Platform::WeChat))
                                }
                                _ => Action::Ignore,
                            }),
                        ))
                        .tooltip("新增渠道"),
                    icon_button(
                        Symbol::Delete,
                        "删除当前渠道",
                        ctx,
                        Action::Link(enroll::Event::Delete),
                    )
                    .is_enabled(can)
                    .tooltip("删除当前渠道"),
                    picker,
                ))
                .into()
        };
        Grid::new()
            .columns([FILL, AUTO])
            .column_spacing(8.)
            .children((header, Border::new().grid_column(1).content(tools)))
            .into()
    }
}
