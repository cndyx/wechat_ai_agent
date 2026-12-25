//! Shared WinUI 3 layout helpers, chrome (navigation, toolbar, footer), and page modules.
mod channels;
mod logs;
mod model;
mod overview;
mod sources;
mod virtual_channels;

use super::*;

pub(super) const READ_ONLY: &str = "此渠道目前为只读";
// Line up switches with the native Expander header, before its chevron.
pub(super) const CHEVRON_SPACE: Thickness = Thickness::new(0., 0., 44., 0.);

#[derive(Clone, Copy)]
pub(super) enum Signal {
    Ready,
    Waiting,
    Info,
}

impl Signal {
    pub(super) fn icon(self, size: f64) -> FontIcon {
        let (glyph, color) = match self {
            Self::Ready => ("\u{ec61}", Color::rgb(16, 137, 69)),
            Self::Waiting => ("\u{e7ba}", Color::rgb(193, 114, 0)),
            Self::Info => ("\u{e946}", Color::rgb(0, 120, 212)),
        };
        FontIcon::new()
            .glyph(glyph)
            .foreground(color)
            .font_size(size)
            .vertical_alignment(VerticalAlignment::Center)
    }
}

pub(super) fn status_text(state: Signal, name: &str, detail: String, size: f64) -> Grid {
    Grid::new()
        .columns([AUTO, FILL])
        .column_spacing(12.)
        .children((
            state.icon(size),
            StackPanel::new()
                .grid_column(1)
                .spacing(3.)
                .children((title(name), description(detail))),
        ))
}

pub(super) fn hint(text: impl AsRef<str>) -> TextBlock {
    label(text).text_wrapping(TextWrapping::Wrap)
}

pub(super) fn copy_button(name: &str, id: &str, ctx: &ViewContext<Panel>) -> Button {
    icon_button(
        Symbol::Copy,
        &format!("复制{name}"),
        ctx,
        Action::CopyId(name.to_owned(), id.to_owned()),
    )
}

/// Windows 11 Settings style pop-out icon button (`OpenInNewWindow` glyph).
pub(super) fn popout_button(name: &str, path: PathBuf, ctx: &ViewContext<Panel>) -> Button {
    Button::new()
        .content(
            FontIcon::new()
                .glyph("\u{E8A7}")
                .font_size(14.)
                .vertical_alignment(VerticalAlignment::Center),
        )
        .style(ButtonStyle::Subtle)
        .automation_name(name)
        .on_click(ctx.message(Action::Open(path)))
}

pub(super) fn id_row(name: &str, id: &str, ctx: &ViewContext<Panel>) -> View {
    setting_row(
        label(name),
        row().children((
            Signal::Ready
                .icon(16.)
                .automation_name(format!("已配置{name}")),
            copy_button(name, id, ctx).tooltip(format!("复制{name}")),
        )),
    )
    .into()
}

pub(super) fn id_detail(name: &str, id: &str, ctx: &ViewContext<Panel>) -> View {
    setting_row(
        label(format!("{name}  {id}"))
            .font_size(12.)
            .opacity(0.72)
            .max_lines(1)
            .text_trimming(TextTrimming::CharacterEllipsis)
            .is_text_selection_enabled(true)
            .tooltip(id),
        copy_button(name, id, ctx).tooltip(format!("复制{name}")),
    )
    .into()
}

pub(super) fn card(v: impl Into<View>) -> Border {
    Border::new()
        .background(ThemeBrush::CardBackground)
        .border_brush(ThemeBrush::CardStroke)
        .border_thickness(1.)
        .corner_radius(6.)
        .padding(Thickness::new(16., 14., 16., 14.))
        .content(v)
}

pub(super) fn settings_card(items: Vec<View>) -> Border {
    let rows = items
        .into_iter()
        .enumerate()
        .map(|(i, item)| {
            View::from(
                Border::new()
                    .border_brush(ThemeBrush::CardStroke)
                    .border_thickness(Thickness::new(0., if i == 0 { 0. } else { 1. }, 0., 0.))
                    .padding(Thickness::new(16., 8., 16., 8.))
                    .content(item),
            )
        })
        .collect::<Vec<_>>();
    card(StackPanel::new().children(rows)).padding(0.)
}

pub(super) fn search_add_row(search: TextBox, add: impl Into<View>) -> Grid {
    Grid::new()
        .columns([FILL, AUTO])
        .column_spacing(6.)
        .children((
            search,
            Border::new()
                .grid_column(1)
                .vertical_alignment(VerticalAlignment::Stretch)
                .content(add.into()),
        ))
}

pub(super) fn setting_row(info: impl Into<View>, control: impl Into<View>) -> Grid {
    Grid::new()
        .columns([FILL, AUTO])
        .column_spacing(16.)
        .children((
            Border::new()
                .vertical_alignment(VerticalAlignment::Center)
                .content(info),
            Border::new()
                .grid_column(1)
                .vertical_alignment(VerticalAlignment::Center)
                .content(control),
        ))
}

pub(super) fn scroll(v: impl Into<View>) -> View {
    ScrollViewer::new()
        .content(
            Border::new()
                .margin(Thickness::new(0., 0., 10., 0.))
                .content(v),
        )
        .into()
}

pub(super) fn pair(name: &str, value: impl Into<View>) -> Grid {
    Grid::new()
        .columns([GridLength::Pixel(116.), FILL])
        .column_spacing(8.)
        .children((label(name), Border::new().grid_column(1).content(value)))
}

pub(super) fn value(text: impl AsRef<str>) -> TextBlock {
    label(text)
        .is_text_selection_enabled(true)
        .text_wrapping(TextWrapping::Wrap)
}

/// WinUI 3 `TextBox` stores multiline breaks internally as `\r`. Matching that
/// representation lets `windows-reactor::set_edit_text` skip redundant `SetText()`
/// calls during typing, which otherwise cancel active Windows IME composition.
pub(super) fn to_winui_text(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\n', "\r")
}

pub(super) fn input(
    ctx: &ViewContext<Panel>,
    name: &str,
    text: &str,
    field: Field,
    enabled: bool,
) -> TextBox {
    TextBox::new()
        .automation_name(name)
        .text(to_winui_text(text))
        .is_read_only(!enabled)
        .on_text_changed(ctx.callback(move |s: Rc<str>| {
            Action::Change(field.clone(), s.replace("\r\n", "\n").replace('\r', "\n"))
        }))
}

pub(super) fn choice(
    ctx: &ViewContext<Panel>,
    name: &str,
    items: Vec<(String, String)>,
    selected: &str,
    field: Field,
    enabled: bool,
) -> ComboBox {
    let selected = items.iter().position(|(key, _)| key == selected);
    let (keys, names): (Vec<_>, Vec<_>) = items.into_iter().unzip();
    ComboBox::new()
        .automation_name(name)
        .horizontal_alignment(HorizontalAlignment::Stretch)
        .is_enabled(enabled)
        .items_source(names)
        .selected_index(selected)
        .on_selection_changed(ctx.callback(move |i: Option<usize>| match i {
            Some(i) if Some(i) != selected && i < keys.len() => {
                Action::Change(field.clone(), keys[i].clone())
            }
            _ => Action::Ignore,
        }))
}

pub(super) fn text_area(text: &str, name: &str) -> TextBox {
    TextBox::new()
        .automation_name(name)
        .is_read_only(true)
        .accepts_return(true)
        .horizontal_alignment(HorizontalAlignment::Stretch)
        .vertical_alignment(VerticalAlignment::Stretch)
        .text_wrapping(TextWrapping::Wrap)
        .text(to_winui_text(text))
}

impl Panel {
    pub(super) fn running(&self) -> bool {
        self.snap.pid.is_some()
    }

    pub(super) fn ready(&self) -> bool {
        self.running()
            && !self.restart
            && self.snap.wechat
            && self
                .settings
                .as_ref()
                .is_some_and(|s| self.snap.ready == s.channel_count(Platform::ILink, false))
    }

    pub(super) fn service_status(&self) -> &'static str {
        if self.runtime.is_none() {
            "离线预览"
        } else if self.restart {
            "重启中"
        } else if !self.running() {
            "已停止"
        } else if self.ready() {
            "监听中"
        } else {
            "进程运行中"
        }
    }

    // Offer live destinations and keep any configured existing selections visible.
    pub(super) fn outlets(&self, existing: &[&str]) -> Vec<(String, String)> {
        let mut items = Vec::new();
        let Some(settings) = &self.settings else {
            return items;
        };
        let cfg = &settings.config;
        for contact in &cfg.contacts {
            for channel in &contact.channels {
                let id = &channel.id;
                if channel.platform != Platform::ILink && !existing.contains(&id.as_str()) {
                    continue;
                }
                let name = format!("{} · {}", contact.name, contact.channel_title(id));
                items.push((id.clone(), name));
            }
        }
        for &id in existing {
            if !id.is_empty() && !items.iter().any(|v| v.0 == id) {
                items.push((id.to_owned(), id.to_owned()));
            }
        }
        let mut counts = std::collections::HashMap::new();
        for (_, name) in &items {
            *counts.entry(name.clone()).or_insert(0) += 1;
        }
        for (id, name) in &mut items {
            if counts[name] > 1 {
                name.push_str(" · ");
                name.push_str(id.strip_prefix("ilink:").unwrap_or(id));
            }
        }
        items
    }

    pub(super) fn navigation(&self, ctx: &ViewContext<Self>) -> NavigationView {
        let current = self.page;
        let selectable =
            !self.config_dirty() && self.draft.is_none() && self.confirm.is_none() && !self.restart;
        let item = |i: usize| {
            NavigationViewItem::new()
                .tag(i.to_string())
                .content(PAGES[i].to_owned())
                .is_selected(current == i)
                .selects_on_invoked(selectable)
        };
        let contacts_group = NavigationViewItem::new()
            .icon(Symbol::People)
            .content("联系人与会话".to_owned())
            .selects_on_invoked(false)
            .is_expanded(matches!(current, 0 | VIRTUAL))
            .menu_items(
                [0, VIRTUAL]
                    .into_iter()
                    .map(|i| View::from(item(i)))
                    .collect::<Vec<_>>(),
            );
        let prompts = NavigationViewItem::new()
            .icon(Symbol::Edit)
            .content("消息与提示词".to_owned())
            .selects_on_invoked(false)
            .is_expanded((1..=4).contains(&current))
            .menu_items(
                [1, 2, 4, 3]
                    .into_iter()
                    .map(|i| View::from(item(i)))
                    .collect::<Vec<_>>(),
            );
        let items = (
            item(OVERVIEW).icon(Symbol::Home),
            item(CHANNELS).icon(Symbol::World),
            contacts_group,
            item(MODEL).icon(Symbol::Manage),
            prompts,
            item(LOGS).icon(Symbol::List),
        );
        NavigationView::new()
            .open_pane_length(224.)
            .pane_display_mode(if self.compact_navigation {
                NavigationViewPaneDisplayMode::Auto
            } else {
                NavigationViewPaneDisplayMode::Left
            })
            .is_pane_toggle_button_visible(self.compact_navigation)
            .is_pane_open(!self.compact_navigation)
            .is_back_button_visible(NavigationViewBackButtonVisible::Collapsed)
            .is_settings_visible(false)
            .menu_items(items)
            .footer_menu_items(vec![View::from(
                NavigationViewItem::new()
                    .icon(if self.restart {
                        Symbol::Sync
                    } else if self.running() {
                        Symbol::Play
                    } else {
                        Symbol::Stop
                    })
                    .content(self.service_status().to_owned())
                    .selects_on_invoked(false)
                    .is_hit_test_visible(false),
            )])
            .on_selected_tag_changed(ctx.callback(move |tag: Option<Rc<str>>| {
                match tag.and_then(|t| t.parse().ok()) {
                    Some(page) if selectable && page != current => Action::Page(page),
                    _ => Action::Ignore,
                }
            }))
    }

    pub(super) fn toolbar(&self, ctx: &ViewContext<Self>) -> View {
        let enabled = self.runtime.is_some()
            && !self.restart
            && self.confirm.is_none()
            && !self.config_dirty()
            && self.draft.is_none();
        match self.page {
            OVERVIEW => row()
                .children((
                    action("检查配置", ctx, Action::Drive(Operation::Check)).is_enabled(enabled),
                    action("刷新", ctx, Action::Reload).tooltip("重新读取面板配置和运行状态"),
                ))
                .into(),
            LOGS => row()
                .children((
                    action(
                        if self.paused {
                            "恢复自动刷新"
                        } else {
                            "暂停刷新"
                        },
                        ctx,
                        Action::Pause,
                    ),
                    action("刷新", ctx, Action::Refresh),
                    action(
                        "打开日志文件",
                        ctx,
                        Action::Open(self.log_path.clone().unwrap_or_default()),
                    )
                    .is_enabled(self.log_path.as_ref().is_some_and(|p| p.is_file())),
                ))
                .into(),
            0 | VIRTUAL | CHANNELS | MODEL => Border::new().into(),
            _ => description("模板保存后重启服务生效").into(),
        }
    }

    pub(super) fn footer(&self, ctx: &ViewContext<Self>) -> View {
        if let Some(op) = self.confirm {
            let name = if matches!(op, Operation::Stop) {
                "确认停止"
            } else {
                "确认重启"
            };
            return card(
                Grid::new()
                    .columns([FILL, AUTO])
                    .column_spacing(10.)
                    .children((
                        label("停止会清空尚未提交的资料。请先完成附件处理。")
                            .text_wrapping(TextWrapping::Wrap),
                        row().grid_column(1).children((
                            action("取消", ctx, Action::Drive(Operation::Cancel)),
                            action(name, ctx, Action::Drive(Operation::Confirm))
                                .style(ButtonStyle::Accent),
                        )),
                    )),
            )
            .into();
        }
        let dirty = self.config_dirty() || self.draft.is_some();
        let msg = if !self.status.is_empty() {
            self.status.as_str()
        } else if self.pending_only() {
            "● 未保存 · 可先保存渠道，稍后接入"
        } else if dirty {
            "● 未保存 · 保存后重启 2.0 生效"
        } else if self.page == LOGS {
            "每 2 秒刷新，显示最近约 40 KB"
        } else if self.snap.update_pending {
            "新版服务已就绪，下次从面板启动时生效"
        } else if self.page == OVERVIEW {
            "关闭面板不会停止服务。"
        } else if !self.writable() {
            "来源配置只读"
        } else if self.page == VIRTUAL {
            "虚拟会话无入站回复目标，结果仅通过抄送发出。"
        } else {
            "2.0 配置 · 独立于旧版"
        };
        let prompt = (1..=4).contains(&self.page);
        let msg = if prompt && let Some((_, _, saved)) = self.current_prompt() {
            let text = self.draft.as_ref().unwrap_or(&saved);
            format!(
                "{} 字 · {}",
                text.chars().count(),
                if self.status.is_empty() && !dirty {
                    if self.editor.is_some() {
                        "已保存"
                    } else {
                        "只读"
                    }
                } else {
                    msg
                }
            )
        } else {
            msg.to_owned()
        };
        let mut actions: Vec<View> = vec![];
        if self.page == OVERVIEW {
            actions.push(
                action("查看运行日志", ctx, Action::Page(LOGS))
                    .style(ButtonStyle::TextLink)
                    .into(),
            );
        } else if self.page != LOGS {
            if prompt && self.current_prompt().is_some() && self.editor.is_some() {
                actions.push(
                    action("恢复默认", ctx, Action::RestoreDefault)
                        .style(ButtonStyle::Subtle)
                        .is_enabled(!dirty)
                        .tooltip("加载默认正文，点击保存后写入模板。"),
                );
            }
            actions.push(
                action(
                    if dirty {
                        "撤销修改"
                    } else {
                        "重新加载"
                    },
                    ctx,
                    if dirty {
                        Action::Revert
                    } else {
                        Action::Reload
                    },
                )
                .into(),
            );
            if dirty {
                actions.push(
                    action("保存", ctx, Action::Save)
                        .is_enabled(!self.enrollment.active())
                        .style(ButtonStyle::Accent)
                        .into(),
                );
            }
            if self.running() && !self.pending_only() {
                actions.push(
                    action(
                        if dirty {
                            "保存并重启"
                        } else {
                            "重启服务"
                        },
                        ctx,
                        Action::Drive(Operation::Restart),
                    )
                    .is_enabled(!self.restart)
                    .into(),
                );
            }
        }
        let buttons = row().children(actions);
        Grid::new()
            .columns([FILL, AUTO])
            .column_spacing(10.)
            .children((
                if dirty || !self.status.is_empty() {
                    hint(&msg)
                } else {
                    description(&msg)
                }
                .max_height(54.)
                .tooltip(msg),
                Border::new().grid_column(1).content(buttons),
            ))
            .into()
    }
}
