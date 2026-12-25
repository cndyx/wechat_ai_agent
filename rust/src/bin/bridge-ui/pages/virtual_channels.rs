//! Virtual channels page ("联系人与会话 › 虚拟会话"): daily briefing, Bridge self-ops, etc.
use super::*;
use bridge::model::{SessionKind, TriggerConfig, VIRTUAL_BRIEFING, VIRTUAL_SELF_OPS, VirtualChannel};

fn virtual_desc(id: &str) -> &'static str {
    match id {
        VIRTUAL_BRIEFING => {
            "定时或手动汇总当日重要进展。无入站聊天对象，报告将以抄送消息发送给下方单人，支持引用追问。"
        }
        VIRTUAL_SELF_OPS => {
            "定时巡检或异常事件触发的自检代理。无入站聊天对象，仅在发现异常时抄送管理员，正常时静默。"
        }
        _ => "系统虚拟会话：无入站聊天对象，有意义的结果通过单人抄送或显式 <bridge:cc to=\"姓名\"> 发出。",
    }
}

impl Panel {
    pub(crate) fn visible_virtual_channels(&self) -> Vec<String> {
        let Some(settings) = &self.settings else {
            return Vec::new();
        };
        let term = self.search.trim().to_lowercase();
        settings
            .config
            .virtual_channels
            .iter()
            .filter(|vc| {
                term.is_empty()
                    || vc.name.to_lowercase().contains(&term)
                    || vc.id.to_lowercase().contains(&term)
                    || vc.cc_to.to_lowercase().contains(&term)
                    || vc.trigger.summary().to_lowercase().contains(&term)
            })
            .map(|vc| vc.id.clone())
            .collect()
    }

    pub(crate) fn virtual_selection(&self) -> String {
        let visible = self.visible_virtual_channels();
        if visible.iter().any(|id| id == &self.selected) {
            return self.selected.clone();
        }
        visible.into_iter().next().unwrap_or_default()
    }

    fn virtual_list_item(vc: &VirtualChannel, cc_label: &str) -> DataItem {
        let status = if vc.session.enabled {
            format!("{} · {}", vc.trigger.summary(), cc_label)
        } else {
            "已停用".into()
        };
        let text = StackPanel::new().grid_column(1).spacing(2.).children((
            TextBlock::new()
                .text(&vc.name)
                .font_size(14.)
                .font_weight(FontWeight::SEMI_BOLD)
                .max_lines(1)
                .text_wrapping(TextWrapping::NoWrap)
                .text_trimming(TextTrimming::CharacterEllipsis),
            description(status)
                .max_lines(1)
                .text_wrapping(TextWrapping::NoWrap)
                .text_trimming(TextTrimming::CharacterEllipsis),
        ));
        let icon = TextBlock::new()
            .text(vc.display_icon())
            .font_size(24.)
            .width(36.)
            .text_alignment(TextAlignment::Center)
            .vertical_alignment(VerticalAlignment::Center);
        DataItem::new(vc.id.clone(), &vc.name).content(
            Grid::new()
                .columns([AUTO, FILL])
                .column_spacing(10.)
                .margin(Thickness::new(0., 6., 0., 6.))
                .children((icon, text)),
        )
    }

    pub(crate) fn virtual_channels_page(&self, ctx: &ViewContext<Self>) -> View {
        let cfg = &self.settings.as_ref().unwrap().config;
        let dirty = self.config_dirty() || self.draft.is_some();
        let visible = self.visible_virtual_channels();
        let current_id = self.selected_id().unwrap_or_default();

        let mut items = Vec::with_capacity(visible.len());
        let mut selected = None;
        for id in &visible {
            if let Some(vc) = cfg.virtual_channel(id) {
                if id == current_id {
                    selected = Some(items.len());
                }
                let cc_label = cfg
                    .virtual_cc_recipient_name(vc)
                    .map(|name| format!("抄送 {name}"))
                    .unwrap_or_else(|| "仅显式抄送".into());
                items.push(Self::virtual_list_item(vc, &cc_label));
            }
        }
        let ids = visible.clone();
        let search = TextBox::new()
            .placeholder_text("搜索虚拟会话")
            .automation_name("搜索")
            .text(&self.search)
            .is_enabled(!dirty)
            .on_text_changed(ctx.callback(Action::Search));
        let add = Button::new()
            .content(SymbolIcon::new().symbol(Symbol::Add))
            .width(32.)
            .height(32.)
            .padding(0.)
            .automation_name("新增虚拟会话")
            .is_enabled(self.writable() && !dirty)
            .on_click(ctx.message(Action::AddVirtualChannel))
            .tooltip("新增虚拟会话");
        let list = ListView::new()
            .items(items)
            .selected_index(selected)
            .grid_row(1)
            .is_enabled(!dirty)
            .automation_name("虚拟会话")
            .on_selection_changed(ctx.callback(move |v: Option<usize>| {
                let id = v.and_then(|i| ids.get(i)).cloned().unwrap_or_default();
                Action::Select(VIRTUAL, id)
            }));
        let sidebar = Grid::new()
            .rows([AUTO, FILL, AUTO])
            .row_spacing(8.)
            .children((
                pages::search_add_row(search, add),
                list,
                label(format!("共 {} 项虚拟会话", visible.len())).grid_row(2),
            ));

        let right: View = if let Some(vc) = cfg.virtual_channel(current_id) {
            let writable = self.writable();
            let id = vc.id.clone();
            let is_builtin = matches!(vc.id.as_str(), VIRTUAL_BRIEFING | VIRTUAL_SELF_OPS);

            let mut header_controls: Vec<View> = Vec::new();
            if !is_builtin {
                header_controls.push(
                    icon_button(
                        Symbol::Delete,
                        "删除虚拟会话",
                        ctx,
                        Action::DeleteVirtualChannel(id.clone()),
                    )
                    .is_enabled(writable)
                    .tooltip("删除此自定义虚拟会话"),
                );
            }
            header_controls.push(
                ToggleSwitch::new()
                    .on_content("已启用")
                    .off_content("已停用")
                    .is_on(vc.session.enabled)
                    .is_enabled(writable)
                    .on_toggled(ctx.callback({
                        let id = id.clone();
                        move |on| Action::Change(Field::VirtualEnabled(id.clone(), on), String::new())
                    }))
                    .into(),
            );
            let header = setting_row(
                StackPanel::new().spacing(2.).children((
                    title(&vc.name)
                        .font_size(22.)
                        .text_wrapping(TextWrapping::Wrap),
                    description(virtual_desc(&vc.id)),
                )),
                row().spacing(8.).children(header_controls),
            );

            let mut cc_choices = vec![(
                String::new(),
                "不自动抄送（仅模型显式 <bridge:cc to=\"姓名\">）".into(),
            )];
            cc_choices.extend(self.outlets(&[vc.cc_to.as_str()]));
            let cc_selector = choice(
                ctx,
                "单人抄送对象",
                cc_choices,
                &vc.cc_to,
                Field::VirtualCcTo(id.clone()),
                writable,
            )
            .min_width(240.);

            let live_ready = self.running() && !dirty;
            let run_state = self.snap.virtual_state.channels.get(&vc.id);
            let run_summary = match run_state {
                Some(st) if !st.last_run_at.is_empty() => format!(
                    "上次执行 {} · {}（{}）",
                    st.last_run_at,
                    if st.last_summary.is_empty() {
                        &st.last_status
                    } else {
                        &st.last_summary
                    },
                    st.last_status
                ),
                _ => "尚未执行过".into(),
            };
            let runtime_row = setting_row(
                StackPanel::new().spacing(2.).children((
                    label("运行与手动控制"),
                    description(run_summary),
                )),
                row().spacing(6.).children((
                    action("立即执行一次", ctx, Action::TriggerVirtual(id.clone()))
                        .style(ButtonStyle::Accent)
                        .is_enabled(live_ready && vc.session.enabled),
                    action("重置会话", ctx, Action::ResetSession(id.clone()))
                        .is_enabled(live_ready),
                )),
            );

            let trigger_kind_key = match &vc.trigger {
                TriggerConfig::Manual => "manual",
                TriggerConfig::Daily { .. } => "daily",
                TriggerConfig::Health { .. } => "health",
            };
            let trigger_kind_selector = choice(
                ctx,
                "触发方式",
                vec![
                    ("manual".into(), "仅手动触发".into()),
                    ("daily".into(), "每日定时（北京时间）".into()),
                    ("health".into(), "定时健康巡检与冷却".into()),
                ],
                trigger_kind_key,
                Field::VirtualTriggerKind(id.clone()),
                writable,
            )
            .min_width(200.);

            let mut trigger_rows: Vec<View> = vec![
                id_row("虚拟通道 ID", &vc.id, ctx),
                setting_row(
                    StackPanel::new().spacing(2.).children((
                        label("虚拟会话名称"),
                        description("用于左侧列表与抄送消息来源标题（<contact.name>）。"),
                    )),
                    input(
                        ctx,
                        "虚拟会话名称",
                        &vc.name,
                        Field::VirtualName(id.clone()),
                        writable,
                    )
                    .width(220.),
                )
                .into(),
                runtime_row.into(),
                setting_row(
                    StackPanel::new().spacing(2.).children((
                        label("会话图标"),
                        description("用于消息模板中的 <contact.icon>（如抄送消息来源），留空使用默认图标。"),
                    )),
                    input(
                        ctx,
                        "会话图标",
                        &vc.icon,
                        Field::VirtualIcon(id.clone()),
                        writable,
                    )
                    .width(96.)
                    .placeholder_text(VirtualChannel::default_icon(&vc.id)),
                )
                .into(),
                if let Some(native) = self.bindings.get(&vc.id) {
                    id_row(&format!("{} 会话 ID", cfg.backend_name()), native, ctx)
                } else {
                    setting_row(
                        label(format!("{} 会话 ID", cfg.backend_name())),
                        description("首次触发时创建"),
                    )
                    .into()
                },
                setting_row(
                    StackPanel::new().spacing(2.).children((
                        label("单人抄送对象"),
                        description("仅抄送单人；虚拟会话无入站回复目标，收件人可直接在聊天中引用追问。"),
                    )),
                    cc_selector,
                )
                .into(),
                setting_row(
                    StackPanel::new().spacing(2.).children((
                        label("触发方式"),
                        description("选择手动、每日北京时间定时或周期健康巡检。"),
                    )),
                    trigger_kind_selector,
                )
                .into(),
            ];

            match &vc.trigger {
                TriggerConfig::Daily { time } => {
                    trigger_rows.push(
                        setting_row(
                            StackPanel::new().spacing(2.).children((
                                label("每日执行时间（北京时间）"),
                                description("格式 HH:MM（如 21:00），留空表示仅手动触发。"),
                            )),
                            input(
                                ctx,
                                "每日执行时间",
                                time,
                                Field::VirtualDailyTime(id.clone()),
                                writable,
                            )
                            .width(140.)
                            .placeholder_text("HH:MM"),
                        )
                        .into(),
                    );
                }
                TriggerConfig::Health {
                    interval_minutes,
                    cooldown_minutes,
                } => {
                    trigger_rows.push(
                        setting_row(
                            StackPanel::new().spacing(2.).children((
                                label("巡检间隔（分钟）"),
                                description("定时触发自检的周期，必须大于 0。"),
                            )),
                            input(
                                ctx,
                                "巡检间隔",
                                &interval_minutes.to_string(),
                                Field::VirtualHealthInterval(id.clone()),
                                writable,
                            )
                            .width(120.),
                        )
                        .into(),
                    );
                    trigger_rows.push(
                        setting_row(
                            StackPanel::new().spacing(2.).children((
                                label("告警冷却（分钟）"),
                                description("同类异常触发告警后的最小静默间隔，防止重复刷屏。"),
                            )),
                            input(
                                ctx,
                                "告警冷却",
                                &cooldown_minutes.to_string(),
                                Field::VirtualHealthCooldown(id.clone()),
                                writable,
                            )
                            .width(120.),
                        )
                        .into(),
                    );
                }
                TriggerConfig::Manual => {
                    trigger_rows.push(
                        setting_row(label("触发方式"), description("仅手动触发")).into(),
                    );
                }
            }

            let config_card = settings_card(trigger_rows);
            let details: View = if vc.session.enabled {
                Grid::new()
                    .rows([AUTO, FILL])
                    .row_spacing(12.)
                    .children((
                        config_card,
                        Border::new()
                            .grid_row(1)
                            .min_height(180.)
                            .content(self.base_instructions_editor(
                                ctx,
                                &vc.id,
                                SessionKind::Virtual,
                                &vc.session,
                            )),
                    ))
                    .into()
            } else {
                config_card.into()
            };
            Grid::new()
                .rows([AUTO, FILL])
                .row_spacing(12.)
                .children((header, Border::new().grid_row(1).content(scroll(details))))
                .into()
        } else {
            hint("没有匹配的虚拟会话").into()
        };

        Grid::new()
            .columns([GridLength::Pixel(236.), FILL])
            .column_spacing(18.)
            .children((sidebar, Border::new().grid_column(1).content(right)))
            .into()
    }
}
