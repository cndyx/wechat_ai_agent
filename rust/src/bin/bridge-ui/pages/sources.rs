//! Contacts & channels detail view ("联系人与会话").
use super::*;

impl Panel {
    pub(crate) fn prompt_preview(&self) -> Result<String> {
        let id = self.selected_id().context("没有找到目标会话")?;
        let s = self.settings.as_ref().context("没有来源配置")?;
        let live = self.config.as_ref().context("没有配置")?;
        let mut cfg = s.config.clone();
        cfg.templates = live.templates.clone();
        cfg.roles = live.roles.clone();
        let templates = bridge::templates::Templates::new(&cfg.templates)?;
        bridge::prompt::build_base_instructions(&cfg, id, &templates)
    }

    fn access_row(
        &self,
        ctx: &ViewContext<Self>,
        entry: &Channel,
        platform: Platform,
        is_group: bool,
    ) -> View {
        let sc = &self.settings.as_ref().unwrap().config;
        let pending = self.pending().is_some();
        let staged = match &self.settings.as_ref().unwrap().channel_change {
            Some(settings::ChannelChange::Add { channel_id, .. }) => Some(channel_id),
            _ => None,
        };
        let personal = platform == Platform::WeChat && !is_group;
        let title = match platform {
            Platform::WeChat if is_group => "群聊接入状态",
            Platform::WeChat => "绑定 与个微Bot的私聊",
            Platform::ILink => "接入 微信 iLink",
            Platform::WeCom => "企微接入状态",
        };
        let (signal, status) = if staged.is_some() {
            (Signal::Info, "待保存")
        } else if pending {
            (Signal::Info, if personal { "未绑定" } else { "未接入" })
        } else if platform == Platform::WeCom {
            (Signal::Info, "已暂停")
        } else {
            (Signal::Ready, if personal { "已绑定" } else { "已接入" })
        };
        let detail = self.connection_form(ctx).unwrap_or_else(|| {
            let mut fields: Vec<View> = Vec::new();
            if platform == Platform::WeChat && is_group && pending {
                let staged_id = staged.map(String::as_str).unwrap_or(entry.id.as_str());
                fields.push(
                    setting_row(
                        description(
                            "从 个微Bot🤖 已同步的本机微信群列表中直接选择，或在下方手动填写群 ID。",
                        ),
                        action("从微信选择群聊", ctx, Action::Link(enroll::Event::Wechat))
                            .is_enabled(
                                staged.is_none()
                                    && self.writable()
                                    && !self.editing_name
                                    && sc.wechat.is_configured(),
                            )
                            .style(ButtonStyle::Accent),
                    )
                    .into(),
                );
                fields.push(
                    setting_row(
                        StackPanel::new().spacing(2.).children((
                            label("微信群聊 ID（手动兜底）"),
                            description("输入以 @chatroom 结尾的个人微信群 ID，点击保存后接入。"),
                        )),
                        input(
                            ctx,
                            "微信群聊 ID",
                            staged_id,
                            Field::PendingGroupId,
                            self.writable() && !self.editing_name,
                        )
                        .width(240.)
                        .placeholder_text("例如 1234567890@chatroom"),
                    )
                    .into(),
                );
            } else if platform == Platform::ILink || personal {
                let (hint, button) = if platform == Platform::ILink {
                    let label = "微信扫码接入";
                    let button = Button::new()
                        .automation_name(label)
                        .content(
                            row().spacing(8.).children((
                                FontIcon::new()
                                    .glyph("\u{ED14}")
                                    .font_size(16.)
                                    .vertical_alignment(VerticalAlignment::Center),
                                TextBlock::new().text(label),
                            )),
                        )
                        .on_click(ctx.message(Action::Link(enroll::Event::ILink)));
                    (
                        "iLink 仅支持微信私聊。在微信中默认显示名称为 clawbot。",
                        button,
                    )
                } else {
                    (
                        "从 个微Bot🤖 的微信联系人中选择此人的个人微信账号进行绑定。\n个微Bot🤖 的微信二维码名片可以在 iLink 聊天中发送 /bind 获取。",
                        action("绑定", ctx, Action::Link(enroll::Event::Wechat)),
                    )
                };
                fields.push(
                    setting_row(
                        description(hint),
                        button
                            .is_enabled(
                                pending
                                    && staged.is_none()
                                    && self.writable()
                                    && !self.editing_name,
                            )
                            .style(ButtonStyle::Accent),
                    )
                    .into(),
                );
            }
            match platform {
                Platform::WeChat if sc.wechat.is_configured() => {
                    let bot_desc = match sc.wechat.display_name() {
                        Some(name) => format!("{name}（{}）", sc.wechat.account),
                        None => sc.wechat.account.clone(),
                    };
                    fields.push(id_detail("所属个微 Bot", &bot_desc, ctx));
                }
                Platform::WeCom => {
                    if let Some(name) = sc.wecom.display_name() {
                        fields.push(id_detail("所属企微 Bot", name, ctx));
                    }
                }
                _ => {}
            }
            let id = staged.unwrap_or(&entry.id);
            if !id.is_empty() {
                fields.push(id_detail("消息入口 ID", id, ctx));
            }
            StackPanel::new().spacing(4.).children(fields).into()
        });
        Expander::new()
            .automation_name(title)
            .is_expanded(pending || self.enrollment.active())
            .horizontal_alignment(HorizontalAlignment::Stretch)
            .horizontal_content_alignment(HorizontalAlignment::Stretch)
            .header(setting_row(
                label(title),
                row().children((signal.icon(16.), label(status))),
            ))
            .content(detail)
            .into()
    }

    fn conversation_settings(
        &self,
        ctx: &ViewContext<Self>,
        entry: &Channel,
        platform: Platform,
        is_group: bool,
    ) -> View {
        let editable = self.writable() && !self.enrollment.active();
        let toggle =
            |name: &str, on: bool, enabled: bool, field: fn(String, bool) -> Field| {
                let id = entry.id.clone();
                ToggleSwitch::new()
                    .min_width(0.)
                    .automation_name(name)
                    .is_enabled(editable && enabled)
                    .is_on(on)
                    .on_content("开".to_owned())
                    .off_content("关".to_owned())
                    .on_toggled(ctx.callback(move |value| {
                        Action::Change(field(id.clone(), value), String::new())
                    }))
            };

        let session: View = if !entry.session.enabled {
            description("已暂停独立聊天，保留原有会话。").into()
        } else if let Some(native) = self.bindings.get(&entry.id) {
            id_detail("Codex 会话 ID", native, ctx)
        } else {
            description("首次对话时创建 Codex 会话").into()
        };
        let name = "消息接入独立 Codex 聊天";
        let bind = Expander::new()
            .automation_name("独立 Codex 聊天详情")
            .horizontal_alignment(HorizontalAlignment::Stretch)
            .horizontal_content_alignment(HorizontalAlignment::Stretch)
            .header(setting_row(
                hint(name),
                toggle(name, entry.session.enabled, true, Field::BindCodex),
            ))
            .content(
                StackPanel::new()
                    .spacing(10.)
                    .children((session, self.reply_settings(ctx, entry, platform, is_group))),
            );

        let chat: View = if entry.show_merge(is_group) {
            let contact = self.contact();
            let targets = contact.material_targets();
            let target = contact.channel(&entry.merge_into);
            let note = if targets.is_empty() {
                "请先为此联系人接入目标渠道。"
            } else if target.is_some_and(|s| !s.session.enabled) {
                "目标渠道已关闭独立 Codex 聊天，暂不并入。"
            } else {
                platform.merge_hint()
            };
            let picker = choice(
                ctx,
                "目标渠道",
                targets,
                &entry.merge_into,
                Field::MaterialsTo(entry.id.clone()),
                editable && entry.merge_enabled,
            )
            .min_width(160.)
            .margin(CHEVRON_SPACE)
            .placeholder_text("选择此人的渠道");
            let name = "消息并入其他渠道";
            let merge = Expander::new()
                .automation_name("消息并入其他渠道详情")
                .is_expanded(entry.merge_enabled)
                .horizontal_alignment(HorizontalAlignment::Stretch)
                .horizontal_content_alignment(HorizontalAlignment::Stretch)
                .header(setting_row(
                    hint(name),
                    toggle(name, entry.merge_enabled, true, Field::Merge),
                ))
                .content(
                    StackPanel::new()
                        .spacing(10.)
                        .children((description(note), setting_row(label("目标渠道"), picker))),
                );
            StackPanel::new().children((bind, merge)).into()
        } else {
            bind.into()
        };

        let can_send = !platform.is_read_only();
        let name = "通过此渠道向用户发送通知和抄送消息";
        let caption: View = if can_send {
            hint(name).into()
        } else {
            StackPanel::new()
                .spacing(2.)
                .children((hint(name), description(READ_ONLY)))
                .into()
        };
        let notifications = settings_card(vec![
            setting_row(
                caption,
                toggle(
                    name,
                    can_send && entry.notifications,
                    can_send,
                    Field::Notifications,
                )
                .margin(CHEVRON_SPACE),
            )
            .into(),
        ]);
        StackPanel::new()
            .spacing(8.)
            .children((
                title("会话与回复").margin(Thickness::new(0., 4., 0., 0.)),
                chat,
                notifications,
            ))
            .into()
    }

    fn reply_settings(
        &self,
        ctx: &ViewContext<Self>,
        entry: &Channel,
        platform: Platform,
        is_group: bool,
    ) -> View {
        let cfg = &self.settings.as_ref().unwrap().config;
        let read_only = platform.is_read_only();
        let effective_reply = if entry.reply_to.is_empty() && !read_only {
            entry.id.as_str()
        } else {
            entry.reply_to.as_str()
        };
        let original = !read_only && effective_reply == entry.id;
        let mut targets = if is_group {
            self.outlets(&[&cfg.wechat.group_reply_to, &entry.reply_to])
        } else {
            self.contact().reply_candidates(&entry.id)
        };
        if is_group {
            targets.retain(|(id, _)| id != &entry.id);
        }
        let alternative = targets.first().map(|v| v.0.clone());
        let editable = self.writable() && !self.enrollment.active();
        let name = "Codex 回复到此渠道";
        let note = if read_only {
            Some(READ_ONLY)
        } else if !original {
            None
        } else if alternative.is_none() {
            Some("暂无其他可发送渠道")
        } else {
            None
        };
        let caption: View = if let Some(note) = note {
            StackPanel::new()
                .spacing(2.)
                .children((hint(name), description(note)))
                .into()
        } else {
            hint(name).into()
        };
        let id = entry.id.clone();
        let alternate_id = alternative.clone();
        let header = setting_row(
            caption,
            ToggleSwitch::new()
                .min_width(0.)
                .automation_name(name)
                .margin(CHEVRON_SPACE)
                .is_on(original)
                .is_enabled(editable && !read_only && (alternative.is_some() || !original))
                .on_content("开".to_owned())
                .off_content("关".to_owned())
                .on_toggled(ctx.callback(move |on| {
                    if on == original {
                        return Action::Ignore;
                    }
                    let target = if on {
                        Some(String::new())
                    } else {
                        alternate_id.clone()
                    };
                    target.map_or(Action::Ignore, |target| {
                        Action::Change(Field::Reply(id.clone()), target)
                    })
                })),
        );
        if original || !entry.session.enabled {
            return header.into();
        }
        let name = "回复目标渠道";
        let mut target = entry.reply_to.as_str();
        if read_only && is_group {
            let default = &cfg.wechat.group_reply_to;
            let caption = targets.iter().find(|(id, _)| id == default).map_or_else(
                || "跟随群聊默认出口".to_owned(),
                |(_, name)| format!("默认 · {name}"),
            );
            targets.insert(0, (String::new(), caption));
            if target.is_empty() {
                target = default;
            }
        } else if read_only && target.is_empty() {
            target = alternative.as_deref().unwrap_or_default();
        }
        let selected = if is_group {
            entry.reply_to.as_str()
        } else {
            target
        };
        let selector = choice(
            ctx,
            name,
            targets,
            selected,
            Field::Reply(entry.id.clone()),
            editable && alternative.is_some(),
        )
        .placeholder_text("选择目标渠道");
        let detail = Grid::new()
            .columns([AUTO, FILL, AUTO])
            .column_spacing(10.)
            .children((
                label(name),
                selector.grid_column(1),
                copy_button(name, target, ctx)
                    .is_enabled(!target.is_empty())
                    .grid_column(2)
                    .tooltip("复制目标 ID"),
            ));
        StackPanel::new()
            .spacing(10.)
            .children((
                header,
                Border::new()
                    .border_brush(ThemeBrush::CardStroke)
                    .border_thickness(Thickness::new(0., 1., 0., 0.))
                    .padding(Thickness::new(20., 10., 0., 0.))
                    .content(detail),
            ))
            .into()
    }

    pub(super) fn base_instructions_editor(
        &self,
        ctx: &ViewContext<Self>,
        id: &str,
        kind: bridge::model::SessionKind,
        session: &SessionConfig,
    ) -> View {
        let preview = self.preview;
        let default_pattern = SessionConfig::default_base(kind);
        let editable = self.writable();
        let heading = setting_row(
            title(if preview {
                "基础指令预览"
            } else {
                "新对话基础指令词"
            })
            .text_wrapping(TextWrapping::Wrap)
            .tooltip(
                "直接编排新对话的基础指令。可引用 <bridge.protocol>、<session.info> 以及 <role.private>/<role.group>/<role.general>；留空使用默认组合。",
            ),
            row().spacing(8.).children((
                action(
                    "填入默认",
                    ctx,
                    Action::Change(
                        Field::BaseInstructions(id.to_owned()),
                        default_pattern.to_owned(),
                    ),
                )
                .is_enabled(editable && !preview && session.base_instructions != default_pattern)
                .style(ButtonStyle::Subtle)
                .tooltip("将默认基础指令模板填入编辑框以便修改"),
                action(
                    if preview { "返回编辑" } else { "预览" },
                    ctx,
                    Action::Preview,
                )
                .is_enabled(self.pending().is_none())
                .style(ButtonStyle::TextLink),
            )),
        );

        let effective = session.effective_pattern(kind);
        let catalog = bridge::templates::Catalog::global();
        let mut vars: Vec<(String, String, String)> = vec![
            (
                "bridge.protocol".into(),
                catalog
                    .var("bridge.protocol")
                    .map(|m| m.label.clone())
                    .unwrap_or_else(|| "桥接协议".into()),
                catalog
                    .var("bridge.protocol")
                    .map(|m| m.desc.clone())
                    .unwrap_or_default(),
            ),
            (
                "session.info".into(),
                catalog
                    .var("session.info")
                    .map(|m| m.label.clone())
                    .unwrap_or_else(|| "会话信息".into()),
                catalog
                    .var("session.info")
                    .map(|m| m.desc.clone())
                    .unwrap_or_default(),
            ),
        ];
        if let Some(cfg) = self.config.as_ref() {
            for (role_label, role_key) in cfg.roles.all_entries() {
                let desc = catalog
                    .var(&role_key)
                    .map(|m| m.desc.clone())
                    .unwrap_or_else(|| format!("自定义预设角色 {role_label}"));
                vars.push((role_key, role_label, desc));
            }
        }
        let mut chip_items: Vec<View> = vec![
            description("引用：")
                .vertical_alignment(VerticalAlignment::Center)
                .into(),
        ];
        for (var, label_text, desc) in vars {
            let token = format!("<{var}>");
            let present = effective.contains(&token);
            let caption = if present {
                format!("✓ {label_text}")
            } else {
                format!("+ {label_text}")
            };
            let tip = format!("{token} · {desc}");
            let mut btn = Button::new()
                .content(caption)
                .padding(Thickness::new(8., 3., 8., 3.))
                .style(ButtonStyle::Subtle)
                .is_enabled(editable && !preview)
                .automation_name(format!("插入变量 {label_text} {token}"));
            if editable && !preview {
                btn = btn.on_click(ctx.message(Action::InsertBaseVar(id.to_owned(), token)));
            }
            chip_items.push(btn.tooltip(tip));
        }
        let chips = ScrollViewer::new()
            .horizontal_scroll_bar_visibility(ScrollBarVisibility::Auto)
            .vertical_scroll_bar_visibility(ScrollBarVisibility::Hidden)
            .content(
                StackPanel::new()
                    .orientation(Orientation::Horizontal)
                    .spacing(6.)
                    .children(chip_items),
            );

        let field = if preview {
            text_area(
                &self.prompt_preview().unwrap_or_else(|e| e.to_string()),
                "基础指令预览",
            )
        } else {
            input(
                ctx,
                "新对话基础指令词",
                &session.base_instructions,
                Field::BaseInstructions(id.to_owned()),
                editable,
            )
            .accepts_return(true)
            .vertical_alignment(VerticalAlignment::Stretch)
            .text_wrapping(TextWrapping::Wrap)
            .placeholder_text(default_pattern)
        };
        Grid::new()
            .rows([AUTO, AUTO, FILL])
            .row_spacing(6.)
            .children((heading, chips.grid_row(1), field.grid_row(2)))
            .into()
    }

    pub(crate) fn sources(&self, ctx: &ViewContext<Self>) -> View {
        let sidebar = self.directory(ctx);
        let right: View = if let Some(current_id) = self.selected_id() {
            let settings = self.settings.as_ref().unwrap();
            let sc = &settings.config;
            let channel_with_platform = if let Some(p) = self.pending() {
                Some((&p.edit, p.platform, self.contact().is_group()))
            } else {
                sc.channel(current_id)
                    .map(|(c, ch)| (ch, ch.platform, c.is_group()))
            };
            let header = Border::new().content(self.channel_header(ctx));
            if let Some(setup) = self.deletion_view() {
                Grid::new()
                    .rows([AUTO, FILL])
                    .row_spacing(12.)
                    .children((header, Border::new().grid_row(1).content(setup)))
                    .into()
            } else if let Some((entry, platform, is_group)) = channel_with_platform {
                let kind = if is_group {
                    bridge::model::SessionKind::Group
                } else {
                    bridge::model::SessionKind::Private
                };
                let info: View = StackPanel::new()
                    .spacing(12.)
                    .children((
                        self.access_row(ctx, entry, platform, is_group),
                        self.conversation_settings(ctx, entry, platform, is_group),
                    ))
                    .into();
                let details = if entry.session.enabled {
                    Grid::new()
                        .rows([AUTO, FILL])
                        .row_spacing(12.)
                        .children((
                            Border::new().content(info),
                            Border::new()
                                .grid_row(1)
                                .min_height(150.)
                                .content(self.base_instructions_editor(
                                    ctx,
                                    &entry.id,
                                    kind,
                                    &entry.session,
                                )),
                        ))
                        .into()
                } else {
                    info
                };
                Grid::new()
                    .rows([AUTO, FILL])
                    .row_spacing(12.)
                    .children((header, Border::new().grid_row(1).content(scroll(details))))
                    .into()
            } else {
                hint("没有匹配的联系人").into()
            }
        } else {
            hint("没有匹配的联系人").into()
        };
        Grid::new()
            .columns([GridLength::Pixel(224.), FILL])
            .column_spacing(18.)
            .children((sidebar, Border::new().grid_column(1).content(right)))
            .into()
    }
}
