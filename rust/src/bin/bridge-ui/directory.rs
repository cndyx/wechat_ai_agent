//! Contacts share one row across their channels. Scheduled briefings are listed separately.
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

    pub(super) fn source_selection(&self) -> usize {
        let term = self.search.trim();
        if !term.is_empty()
            && let Some(i) = self
                .data
                .rows
                .iter()
                .position(|r| r.cells[1].eq_ignore_ascii_case(term))
        {
            return i;
        }
        let visible = self.visible();
        if visible.contains(&self.selected) {
            return self.selected;
        }
        self.settings
            .as_ref()
            .unwrap()
            .contacts
            .iter()
            .flat_map(|c| &c.channels)
            .map(|channel| channel.index)
            .find(|index| visible.contains(index))
            .or_else(|| visible.first().copied())
            .unwrap_or(usize::MAX)
    }

    pub(super) fn directory(&self, ctx: &ViewContext<Self>) -> Grid {
        let sources = &self.config.as_ref().unwrap().sources;
        let contacts = &self.settings.as_ref().unwrap().contacts;
        let dirty = self.config_dirty();
        let visible = self.visible();
        let mut items = Vec::new();
        let mut ids = Vec::new();
        let mut selected = None;
        for contact in contacts {
            let Some(hit) = contact.channels.iter().find(|c| visible.contains(&c.index)) else {
                continue;
            };
            if contact.contains(self.selected) {
                selected = Some(items.len());
                ids.push(sources[self.selected].id.clone());
            } else {
                ids.push(hit.channel_id.clone());
            }
            let mut names = Vec::new();
            for channel in &contact.channels {
                let label = channel.channel_type.chat_name(contact.is_group);
                if !names.contains(&label) {
                    names.push(label);
                }
            }
            let image = contact
                .channels
                .iter()
                .find_map(|c| self.avatars.get(&c.index));
            let avatar = if contact.is_group && image.is_none() {
                symbol_image(Symbol::People)
            } else {
                portrait(image, &contact.name, AVATAR_SIZE)
            };
            items.push(directory_item(
                sources[contact.primary()].id.clone(),
                &contact.name,
                &names.join(" · "),
                avatar,
            ));
        }
        let briefing = sources.last().filter(|s| s.kind() == SourceKind::Briefing);
        if let Some(job) = briefing
            && visible.contains(&(sources.len() - 1))
        {
            if self.selected == sources.len() - 1 {
                selected = Some(items.len());
            }
            items.push(directory_item(
                job.id.clone(),
                &job.label,
                "定时任务 · 已暂停",
                symbol_image(Symbol::CalendarDay),
            ));
            ids.push(job.id.clone());
        }
        let count = if self.search.trim().is_empty() {
            let groups = contacts.iter().filter(|c| c.is_group).count();
            let people = contacts.len() - groups;
            let extra = if briefing.is_some() {
                " · 每日简报"
            } else {
                ""
            };
            format!("{people} 人 · {groups} 个群{extra}")
        } else {
            format!("匹配 {} 项", items.len())
        };
        let list = ListView::new()
            .grid_row(1)
            .items(items)
            .selected_index(selected)
            .is_enabled(!dirty)
            .automation_name("来源与会话")
            .on_selection_changed(ctx.callback(move |v: Option<usize>| {
                Action::Select(0, v.and_then(|i| ids.get(i)).cloned().unwrap_or_default())
            }));
        Grid::new()
            .rows([AUTO, FILL, AUTO])
            .row_spacing(9.)
            .children((
                TextBox::new()
                    .automation_name("搜索来源")
                    .placeholder_text("搜索名称、角色或 ID")
                    .text(&self.search)
                    .is_enabled(!dirty)
                    .on_text_changed(ctx.callback(Action::Search)),
                list,
                description(count).grid_row(2),
            ))
    }

    pub(super) fn channel_header(&self, ctx: &ViewContext<Self>) -> View {
        let selected = &self.config.as_ref().unwrap().sources[self.selected];
        let heading = |name: &str| title(name).font_size(24.).text_wrapping(TextWrapping::Wrap);
        if selected.kind() == SourceKind::Briefing {
            return heading(&selected.label).into();
        }
        let contact = self.contact();
        let channels = &contact.channels;
        let editing = self.editing_name;
        let header: View = if editing {
            let id = selected.id.clone();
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
        if contact.is_group && channels.len() == 1 {
            return Grid::new()
                .columns([FILL, AUTO])
                .children((
                    header,
                    label(contact.channel_title(self.selected)).grid_column(1),
                ))
                .into();
        }
        let mut names = channels
            .iter()
            .map(|c| contact.channel_title(c.index))
            .collect::<Vec<_>>();
        let mut actions = channels
            .iter()
            .map(|c| enroll::Event::Select(c.index))
            .collect::<Vec<_>>();
        let mut selected = channels
            .iter()
            .position(|c| c.index == self.selected)
            .unwrap();
        if !contact.is_group {
            for (index, pending) in self.pending_for_contact() {
                if self.enrollment.pending == Some(index) {
                    selected = names.len();
                }
                let kind = pending.edit.channel_type;
                let status = if matches!(&self.settings.as_ref().unwrap().channel_change, Some(settings::ChannelChange::Add { pending, .. }) if *pending == index)
                {
                    "待保存"
                } else if kind == ChannelType::ILink {
                    "未接入"
                } else {
                    "未绑定"
                };
                names.push(format!("{} · {status}", kind.chat_name(false)));
                actions.push(enroll::Event::Pending(index));
            }
        }
        let dirty = self.config_dirty() && !self.pending_only();
        let picker = ComboBox::new()
            .min_width(186.)
            .items_source(names)
            .selected_index(Some(selected))
            .automation_name("当前渠道")
            .is_enabled(!dirty && !editing)
            .on_selection_changed(ctx.callback(move |v: Option<usize>| match v {
                Some(i) if i != selected && i < actions.len() => Action::Link(actions[i].clone()),
                _ => Action::Ignore,
            }));
        let tools: View = if contact.is_group {
            picker.into()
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
                                MenuItem::item("ilink", ChannelType::ILink.chat_name(false)),
                                MenuItem::item("wechat", ChannelType::WeChatBot.chat_name(false)),
                            ],
                            ctx.callback(|key: Key| match key.as_str() {
                                Some("ilink") => {
                                    Action::Link(enroll::Event::Add(ChannelType::ILink))
                                }
                                Some("wechat") => {
                                    Action::Link(enroll::Event::Add(ChannelType::WeChatBot))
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
