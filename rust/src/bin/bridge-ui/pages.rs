use super::*;
use std::{
    fs,
    io::{Read, Seek, SeekFrom},
};

const READ_ONLY: &str = "此渠道目前为只读";
// Line up switches with the native Expander header, before its chevron.
const CHEVRON_SPACE: Thickness = Thickness::new(0., 0., 44., 0.);

#[derive(Clone, Copy)]
enum Signal {
    Ready,
    Waiting,
    Info,
}

impl Signal {
    fn icon(self, size: f64) -> FontIcon {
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

fn status_text(state: Signal, name: &str, detail: String, size: f64) -> Grid {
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

fn hint(text: impl AsRef<str>) -> TextBlock {
    label(text).text_wrapping(TextWrapping::Wrap)
}
fn copy_button(name: &str, id: &str, ctx: &ViewContext<Panel>) -> Button {
    icon_button(
        Symbol::Copy,
        &format!("复制{name}"),
        ctx,
        Action::CopyId(name.to_owned(), id.to_owned()),
    )
}

fn id_row(name: &str, id: &str, ctx: &ViewContext<Panel>) -> View {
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

fn id_detail(name: &str, id: &str, ctx: &ViewContext<Panel>) -> View {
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

fn card(v: impl Into<View>) -> Border {
    Border::new()
        .background(ThemeBrush::CardBackground)
        .border_brush(ThemeBrush::CardStroke)
        .border_thickness(1.)
        .corner_radius(6.)
        .padding(Thickness::new(16., 14., 16., 14.))
        .content(v)
}
fn settings_card(items: Vec<View>) -> Border {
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

fn setting_row(info: impl Into<View>, control: impl Into<View>) -> Grid {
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
fn scroll(v: impl Into<View>) -> View {
    ScrollViewer::new()
        .content(
            Border::new()
                .margin(Thickness::new(0., 0., 10., 0.))
                .content(v),
        )
        .into()
}
fn pair(name: &str, value: impl Into<View>) -> Grid {
    Grid::new()
        .columns([GridLength::Pixel(116.), FILL])
        .column_spacing(8.)
        .children((label(name), Border::new().grid_column(1).content(value)))
}
fn value(text: impl AsRef<str>) -> TextBlock {
    label(text)
        .is_text_selection_enabled(true)
        .text_wrapping(TextWrapping::Wrap)
}
fn input(ctx: &ViewContext<Panel>, name: &str, text: &str, field: Field, enabled: bool) -> TextBox {
    TextBox::new()
        .automation_name(name)
        .text(text)
        .is_read_only(!enabled)
        .on_text_changed(ctx.callback(move |s: Rc<str>| {
            Action::Change(field.clone(), s.replace("\r\n", "\n").replace('\r', "\n"))
        }))
}
fn choice(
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
fn text_area(text: &str, name: &str) -> TextBox {
    TextBox::new()
        .automation_name(name)
        .is_read_only(true)
        .accepts_return(true)
        .horizontal_alignment(HorizontalAlignment::Stretch)
        .vertical_alignment(VerticalAlignment::Stretch)
        .text_wrapping(TextWrapping::Wrap)
        .text(text)
}
fn problem(line: &str) -> bool {
    [
        "ERROR",
        "WARN",
        "失败",
        "异常",
        "错误",
        "超时",
        "未完成",
        "重连",
        "未发送",
        "停止",
        "Error:",
        "panic",
    ]
    .iter()
    .any(|x| line.contains(x))
}
const LOG_FILES: [&str; 4] = [
    "2.0 接管日志",
    "relay.log",
    "relay.stderr.log",
    "relay.stdout.log",
];

impl Panel {
    fn running(&self) -> bool {
        self.snap.pid.is_some()
    }
    fn ready(&self) -> bool {
        self.running()
            && !self.restart
            && self.snap.wechat
            && self
                .settings
                .as_ref()
                .is_some_and(|s| self.snap.ready == s.channel_count(ChannelType::ILink, false))
    }
    fn service_status(&self) -> &'static str {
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
    // Offer live destinations and keep any configured legacy selections visible.
    pub(super) fn outlets(&self, existing: &[&str]) -> Vec<(String, String)> {
        let mut items = Vec::new();
        let Some(settings) = &self.settings else {
            return items;
        };
        for contact in &settings.contacts {
            for channel in &contact.channels {
                let id = &channel.channel_id;
                if channel.channel_type != ChannelType::ILink && !existing.contains(&id.as_str()) {
                    continue;
                }
                let name = format!(
                    "{} · {}",
                    contact.name,
                    contact.channel_title(channel.index)
                );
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
        let prompts = NavigationViewItem::new()
            .icon(Symbol::Edit)
            .content("提示词与消息".to_owned())
            .selects_on_invoked(false)
            .is_expanded((1..=3).contains(&current))
            .menu_items((1..=3).map(|i| View::from(item(i))).collect::<Vec<_>>());
        let items = (
            item(OVERVIEW).icon(Symbol::Home),
            item(CHANNELS).icon(Symbol::World),
            item(0).icon(Symbol::People),
            prompts,
            item(4).icon(Symbol::Contact),
            item(BRIEFING).icon(Symbol::CalendarDay),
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
            0 | CHANNELS => Border::new().into(),
            BRIEFING => hint("接管测试期间暂停调度").into(),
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
        } else if self.page == BRIEFING {
            "预设接收组和时间，暂停期间不发送。"
        } else {
            "2.0 配置 · 独立于旧版"
        };
        let prompt = (1..=4).contains(&self.page);
        let msg = if prompt && let Some(entry) = self.current() {
            let text = self.draft.as_ref().unwrap_or(&entry.detail);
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
            if prompt && self.current().is_some() && self.editor.is_some() {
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
            if self.running() && self.page != BRIEFING && !self.pending_only() {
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

    pub(super) fn overview(&self, ctx: &ViewContext<Self>) -> View {
        let cfg = self.config.as_ref().unwrap();
        let s = self.settings.as_ref().unwrap();
        let total = s.channel_count(ChannelType::ILink, false);
        let private = s.channel_count(ChannelType::WeChatBot, false);
        let groups = s.channel_count(ChannelType::WeChatBot, true);
        let chats = s.contacts.iter().filter(|c| c.is_group).count();
        let people = s.contacts.len() - chats;
        let running = self.running() && !self.restart;
        let enabled = self.runtime.is_some() && !self.restart && self.confirm.is_none();
        let control = if self.running() {
            row()
                .children((
                    action("重启服务", ctx, Action::Drive(Operation::Restart)).is_enabled(enabled),
                    action("停止服务", ctx, Action::Drive(Operation::Stop)).is_enabled(enabled),
                ))
                .into()
        } else {
            View::from(
                action("启动服务", ctx, Action::Drive(Operation::Start))
                    .style(ButtonStyle::Accent)
                    .is_enabled(enabled),
            )
        };
        let model = if cfg.model.is_empty() {
            "CLI 默认"
        } else {
            &cfg.model
        };
        let pid = self
            .snap
            .pid
            .map(|p| format!("  ·  进程 {p}"))
            .unwrap_or_default();
        let main = card(setting_row(
            status_text(
                if self.ready() {
                    Signal::Ready
                } else if running {
                    Signal::Waiting
                } else {
                    Signal::Info
                },
                self.service_status(),
                format!("{}  ·  {model}{pid}", cfg.backend_name()),
                26.,
            ),
            control,
        ));
        let channels = setting_row(
            title("消息接入"),
            action("管理渠道", ctx, Action::Page(CHANNELS)).style(ButtonStyle::TextLink),
        );
        let channel = |col, name, ready, note: String| {
            let (state, detail) = if !running {
                (Signal::Info, "未监听".to_owned())
            } else if ready {
                (Signal::Ready, note)
            } else {
                (Signal::Waiting, note)
            };
            card(status_text(state, name, detail, 19.)).grid_column(col)
        };
        let connections = Grid::new()
            .columns([FILL, FILL])
            .column_spacing(10.)
            .children((
                channel(
                    0,
                    "iLink",
                    total > 0 && self.snap.ready == total,
                    if total == 0 {
                        "未配置账号".into()
                    } else {
                        format!("{} / {total} 个账号已响应", self.snap.ready)
                    },
                ),
                channel(
                    1,
                    "个人微信 Bot",
                    self.snap.wechat,
                    if self.snap.wechat {
                        format!(
                            "{}监听 · {private} 个私聊，{groups} 个群",
                            ChannelType::WeChatBot.access_mode(cfg)
                        )
                    } else {
                        "监听尚未就绪".into()
                    },
                ),
            ));
        let paused = row().children((
            Signal::Info.icon(16.),
            hint("接管测试期间，企业微信与每日简报已暂停。"),
        ));
        let sources = card(setting_row(
            StackPanel::new().spacing(3.).children((
                title("来源与会话"),
                description(format!(
                    "{people} 人 · {chats} 个群 · {} 个已绑定会话",
                    self.bindings
                        .keys()
                        .filter(|id| id.as_str() != bridge::config::BRIEFING)
                        .count()
                )),
            )),
            action("管理会话", ctx, Action::Page(0)),
        ));
        let folder = |key: &str, p: &Path| {
            setting_row(
                pair(key, value(p.to_string_lossy())),
                action("打开", ctx, Action::Open(p.to_owned())).is_enabled(p.is_dir()),
            )
        };
        let dirs = card(StackPanel::new().spacing(8.).children((
            folder("工作目录", &cfg.working_directory),
            folder("数据目录", &cfg.state_dir),
            folder("附件缓存", &cfg.state_dir.join("media")),
        )));
        scroll(
            StackPanel::new().spacing(12.).children((
                main,
                StackPanel::new()
                    .spacing(8.)
                    .children((channels, connections, paused)),
                sources,
                dirs,
            )),
        )
    }
    pub(super) fn channels(&self, ctx: &ViewContext<Self>) -> View {
        let cfg = self.config.as_ref().unwrap();
        let s = self.settings.as_ref().unwrap();
        let can = self.writable();
        let accounts = self.outlets(&[&s.group_reply_to]);
        let n = s.channel_count(ChannelType::WeChatBot, false);
        let groups = s.channel_count(ChannelType::WeChatBot, true);
        let total = s.channel_count(ChannelType::ILink, false);
        let names = s
            .contacts
            .iter()
            .filter(|c| {
                c.channels
                    .iter()
                    .any(|ch| ch.channel_type == ChannelType::ILink)
            })
            .map(|c| c.name.as_str())
            .collect::<Vec<_>>()
            .join("、");
        let ilink = card(setting_row(
            StackPanel::new().spacing(3.).children((
                title("个人微信 iLink").tooltip("微信官方 Bot API，接收私聊并回复。"),
                description(if total == 0 {
                    "尚未接入账号".into()
                } else {
                    format!("{total} 个账号 · {names}")
                })
                .is_text_selection_enabled(true),
            )),
            action("管理来源与会话", ctx, Action::Page(0)).is_enabled(!self.config_dirty()),
        ));

        let bot = StackPanel::new().spacing(3.).children((
            setting_row(
                title("个人微信 Bot"),
                description(format!("{n} 个私聊 · {groups} 个群")),
            ),
            description("个人微信小号，需要小号在本机微信常驻。能接受微信转发和接入群聊。"),
        ));
        let mut mode = ChannelType::WeChatBot.access_mode(cfg).to_owned();
        if cfg.state_dir.join("wechat-contact-qr.jpg").is_file() {
            mode.push_str(" · 名片已配置");
        }
        let account = card(setting_row(
            StackPanel::new().spacing(2.).children((
                label("微信账号目录"),
                description(&cfg.account).is_text_selection_enabled(true),
            )),
            label(mode).tooltip("只读模式下，个人微信不发送消息。群聊回复可转到 iLink。"),
        ));
        let prefix = card(setting_row(
            label("群聊指令前缀"),
            input(ctx, "群聊指令前缀", &s.prefix, Field::Prefix, can)
                .width(176.)
                .tooltip("群内以此前缀开头的消息会作为指令提交。"),
        ));
        let target = card(setting_row(
            label("群聊默认回复对象"),
            choice(
                ctx,
                "默认群聊出口",
                accounts,
                &s.group_reply_to,
                Field::Outlet,
                can,
            )
            .width(176.),
        ));
        let prefer_sender = card(setting_row(
            StackPanel::new().spacing(2.).children((
                label("优先回复指令发送人"),
                description("发送人已绑定 iLink 时，通过 iLink 私聊回复。"),
            )),
            ToggleSwitch::new()
                .automation_name("优先回复指令发送人")
                .min_width(0.)
                .is_enabled(can)
                .is_on(s.prefer_group_sender)
                .on_content("开".to_owned())
                .off_content("关".to_owned())
                .on_toggled(ctx.callback(|enabled| {
                    Action::Change(Field::PreferSender(enabled), String::new())
                })),
        ));
        let wechat =
            StackPanel::new()
                .spacing(6.)
                .children((bot, account, prefix, target, prefer_sender));

        let wecom = card(setting_row(
            title("企业微信 Bot"),
            label("已暂停").tooltip("接管测试期间保留原有凭据。"),
        ));
        scroll(
            StackPanel::new()
                .spacing(16.)
                .children((ilink, wechat, wecom)),
        )
    }
    pub(super) fn models_bar(&self, ctx: &ViewContext<Self>) -> Border {
        let s = self.settings.as_ref().unwrap();
        let mut options = vec![(String::new(), "跟随 CLI 默认".to_string())];
        for m in self.models.iter().chain(std::iter::once(&s.model)) {
            if !options.iter().any(|(k, _)| k == m) {
                options.push((m.clone(), m.clone()));
            }
        }
        let can = self.writable();
        card(
            Grid::new()
                .columns([AUTO, FILL, AUTO])
                .column_spacing(12.)
                .children((
                    StackPanel::new().children((
                        title(self.config.as_ref().unwrap().backend_name()),
                        description(if self.runtime.is_some() {
                            "桌面端 CLI  ·  工作区可写"
                        } else {
                            "离线预览"
                        }),
                    )),
                    choice(ctx, "模型", options, &s.model, Field::Model, can)
                        .grid_column(1)
                        .vertical_alignment(VerticalAlignment::Center),
                    action("刷新模型", ctx, Action::LoadModels)
                        .is_enabled(can)
                        .grid_column(2)
                        .vertical_alignment(VerticalAlignment::Center),
                )),
        )
    }
    pub(super) fn briefing(&self, ctx: &ViewContext<Self>) -> View {
        let cfg = self.config.as_ref().unwrap();
        let s = self.settings.as_ref().unwrap();
        let dir = cfg.state_dir.join("briefings");
        let prev = fs::read(dir.join("state.json"))
            .ok()
            .and_then(|b| serde_json::from_slice::<serde_json::Value>(&b).ok())
            .unwrap_or_default();
        let report = prev["report"]
            .as_str()
            .map(PathBuf::from)
            .unwrap_or_default();
        let delivery = match prev["delivery"].as_str() {
            Some("failed") => "发送失败",
            Some("sent") => "已发送",
            Some(other) => other,
            None => "无发送记录",
        };
        let overview = card(
            StackPanel::new().spacing(8.).children((
                title("最近简报"),
                pair(
                    "最近一次",
                    value(format!(
                        "{}     ·     {}",
                        prev["last_attempt_date"].as_str().unwrap_or("暂无"),
                        delivery
                    )),
                ),
                pair(
                    "简报会话 ID",
                    value(prev["session_id"].as_str().unwrap_or("尚未生成")),
                ),
                row().children((
                    action("打开最近简报", ctx, Action::Open(report.clone()))
                        .is_enabled(report.is_file()),
                    action("打开简报目录", ctx, Action::Open(dir.clone())).is_enabled(dir.is_dir()),
                )),
            )),
        );
        let accounts = self
            .outlets(&[])
            .into_iter()
            .map(|(id, name)| {
                View::from(
                    Grid::new()
                        .columns([GridLength::Pixel(205.), FILL])
                        .children((
                            CheckBox::new()
                                .content(name)
                                .is_checked(s.recipients.contains(&id))
                                .is_enabled(self.writable())
                                .on_click(ctx.message(Action::Change(
                                    Field::Recipient(id.clone()),
                                    String::new(),
                                ))),
                            value(id).grid_column(1),
                        )),
                )
            })
            .collect::<Vec<_>>();
        let schedule = card(
            StackPanel::new().spacing(7.).children((
                title(format!(
                    "简报接收组     ·     {} 个出口",
                    s.recipients.len()
                )),
                description("按消息出口 ID 抄送。简报会话仅生成报告，不接收消息。"),
                StackPanel::new().spacing(4.).children(accounts),
                pair(
                    "北京时间",
                    input(
                        ctx,
                        "生成时间",
                        &s.briefing_time,
                        Field::Schedule,
                        self.writable(),
                    )
                    .placeholder_text("HH:MM   留空仅手动生成"),
                ),
            )),
        );
        scroll(
            StackPanel::new()
                .spacing(12.)
                .children((overview, schedule)),
        )
    }
    pub(super) fn read_logs(&mut self) -> Result<()> {
        self.log_path = if self.log_index == 0 {
            self.snap.log_path.clone()
        } else {
            self.config
                .as_ref()
                .map(|c| c.state_dir.join(LOG_FILES[self.log_index]))
        };
        self.log = String::new();
        if self.log_index == 0 {
            self.log.clone_from(&self.snap.log);
        } else if let Some(p) = &self.log_path
            && p.is_file()
        {
            let mut file = fs::File::open(p)?;
            file.seek(SeekFrom::Start(
                file.metadata()?.len().saturating_sub(40960),
            ))?;
            let mut buf = vec![];
            file.read_to_end(&mut buf)?;
            self.log = String::from_utf8_lossy(&buf).into_owned();
        }
        Ok(())
    }
    pub(super) fn logs(&self, ctx: &ViewContext<Self>) -> View {
        let filter = self.search.trim().to_lowercase();
        let rows = self
            .log
            .lines()
            .rev()
            .filter(|s| (!self.errors_only || problem(s)) && s.to_lowercase().contains(&filter))
            .collect::<Vec<_>>();
        let text = if rows.is_empty() {
            "暂无匹配日志".to_owned()
        } else {
            rows.join("\n")
        };
        let controls = Grid::new()
            .columns([GridLength::Pixel(200.), FILL, AUTO])
            .column_spacing(12.)
            .children((
                ComboBox::new()
                    .items_source(LOG_FILES)
                    .selected_index(self.log_index)
                    .horizontal_alignment(HorizontalAlignment::Stretch)
                    .automation_name("日志文件")
                    .on_selection_changed(ctx.callback(|idx: Option<usize>| {
                        idx.map(Action::LogFile).unwrap_or(Action::Ignore)
                    })),
                TextBox::new()
                    .grid_column(1)
                    .automation_name("搜索日志")
                    .text(&self.search)
                    .placeholder_text("搜索来源、任务编号或错误信息")
                    .on_text_changed(ctx.callback(Action::Search)),
                CheckBox::new()
                    .grid_column(2)
                    .is_checked(self.errors_only)
                    .content("仅看异常".to_owned())
                    .on_click(ctx.message(Action::FilterErrors)),
            ));
        let name = self
            .log_path
            .as_ref()
            .and_then(|p| p.file_name())
            .unwrap_or_default()
            .to_string_lossy();
        Grid::new()
            .rows([AUTO, AUTO, FILL])
            .row_spacing(9.)
            .children((
                controls,
                description(format!("{name}  ·  {} 行，最新在上", rows.len())).grid_row(1),
                text_area(&text, "日志内容").grid_row(2),
            ))
            .into()
    }

    pub(super) fn prompt_preview(&self) -> Result<String> {
        let s = self.settings.as_ref().context("没有来源配置")?;
        let mut cfg = self.config.clone().context("没有配置")?;
        let source = cfg
            .sources
            .get_mut(self.selected)
            .context("没有找到目标会话")?;
        let session = if let Some(channel) = s.channel(self.selected) {
            source.label = channel.label(&self.contact().name);
            source.merge_enabled = Some(channel.merge_enabled);
            source.materials_to.clone_from(&channel.merge_target);
            &channel.session
        } else {
            s.briefing.as_ref().context("没有简报会话")?
        };
        source.codex_enabled = Some(session.enabled);
        source.role.clone_from(&session.role);
        source
            .base_instructions
            .clone_from(&session.base_instructions);
        bridge::templates::Templates::from_config(&cfg)?.base(&cfg, &cfg.sources[self.selected])
    }
    fn access_row(&self, ctx: &ViewContext<Self>, entry: &Channel, is_group: bool) -> View {
        let kind = entry.channel_type;
        let pending = self.pending().is_some();
        let staged = match &self.settings.as_ref().unwrap().channel_change {
            Some(settings::ChannelChange::Add { id, .. }) => Some(id),
            _ => None,
        };
        let personal = kind == ChannelType::WeChatBot && !is_group;
        let title = match kind {
            ChannelType::WeChatBot if is_group => "群聊接入状态",
            ChannelType::WeChatBot => "绑定 与个微Bot的私聊",
            ChannelType::ILink => "接入 微信 iLink",
            ChannelType::WeComBot => "企微接入状态",
        };
        let (signal, status) = if staged.is_some() {
            (Signal::Info, "待保存")
        } else if pending {
            (Signal::Info, if personal { "未绑定" } else { "未接入" })
        } else if kind == ChannelType::WeComBot {
            (Signal::Info, "已暂停")
        } else {
            (Signal::Ready, if personal { "已绑定" } else { "已接入" })
        };
        let detail = self.connection_form(ctx).unwrap_or_else(|| {
            let mut fields: Vec<View> = Vec::new();
            if kind == ChannelType::ILink || personal {
                let (hint, button) = if kind == ChannelType::ILink {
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
            let id = staged.unwrap_or(&entry.channel_id);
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
        is_group: bool,
    ) -> View {
        let editable = self.writable() && !self.enrollment.active();
        let toggle =
            |name: &str, on: bool, enabled: bool, field: fn(String, bool) -> Field| {
                let id = entry.channel_id.clone();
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
        } else if let Some(native) = self.bindings.get(&entry.channel_id) {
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
                    .children((session, self.reply_settings(ctx, entry, is_group))),
            );

        let chat: View = if entry.show_merge(is_group) {
            let contact = self.contact();
            let targets = contact.material_targets();
            let target = contact
                .channels
                .iter()
                .find(|c| c.channel_id == entry.merge_target);
            let note = if targets.is_empty() {
                "请先为此联系人接入目标渠道。"
            } else if target.is_some_and(|s| !s.session.enabled) {
                "目标渠道已关闭独立 Codex 聊天，暂不并入。"
            } else {
                entry.channel_type.merge_hint()
            };
            let picker = choice(
                ctx,
                "目标渠道",
                targets,
                &entry.merge_target,
                Field::MaterialsTo(entry.channel_id.clone()),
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

        let can_send = !entry.channel_type.read_only(self.config.as_ref().unwrap());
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
                    can_send && entry.notifications_enabled,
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

    fn reply_settings(&self, ctx: &ViewContext<Self>, entry: &Channel, is_group: bool) -> View {
        let cfg = self.config.as_ref().unwrap();
        let read_only = entry.channel_type.read_only(cfg);
        let original = !read_only && entry.reply_target == entry.channel_id;
        let settings = self.settings.as_ref().unwrap();
        let mut targets = if is_group {
            self.outlets(&[&settings.group_reply_to, &entry.reply_target])
        } else {
            self.contact().reply_targets(cfg, &entry.channel_id)
        };
        if is_group {
            targets.retain(|(id, _)| id != &entry.channel_id);
        }
        let alternative = targets.first().map(|v| v.0.clone());
        let editable = self.writable() && !self.enrollment.active();
        let name = "Codex 回复到此渠道";
        let note = if read_only {
            Some(READ_ONLY)
        } else if !original {
            Some("跨渠道回复仅保存设置，尚未接入发送。")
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
        let id = entry.channel_id.clone();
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
                        Some(id.clone())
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
        let mut target = entry.reply_target.as_str();
        if read_only && is_group {
            let default = &settings.group_reply_to;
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
            entry.reply_target.as_str()
        } else {
            target
        };
        let selector = choice(
            ctx,
            name,
            targets,
            selected,
            Field::Reply(entry.channel_id.clone()),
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

    fn source_prompt(
        &self,
        ctx: &ViewContext<Self>,
        id: &str,
        is_group: bool,
        session: &SessionSettings,
    ) -> View {
        let preview = self.preview;
        let heading: View = {
            let roles = [
                (
                    "default",
                    if is_group {
                        "默认 · 群聊"
                    } else {
                        "默认 · 私聊"
                    },
                ),
                ("private", "公司私聊"),
                ("group", "群聊"),
                ("general", "通用助手"),
                ("custom", "无预设角色"),
            ];
            let text = session.base_instructions.trim();
            let uses_base = text.is_empty() || text.contains(bridge::config::BASE_REF);
            let role = choice(
                ctx,
                "角色",
                roles
                    .into_iter()
                    .map(|(k, v)| (k.into(), v.into()))
                    .collect(),
                &session.role,
                Field::Role(id.to_owned()),
                self.writable() && uses_base,
            );
            setting_row(
                title(if preview {
                    "基础指令预览"
                } else {
                    "新会话基础指令词"
                })
                .text_wrapping(TextWrapping::Wrap)
                .tooltip(
                    "用 <session.base_instructions> 引用「提示词」中的会话基础指令，留空恢复引用。",
                ),
                row().spacing(10.).children((
                    label("角色"),
                    role.min_width(134.).tooltip(if uses_base {
                        "会话基础指令中的 <role.effective> 使用所选角色。"
                    } else {
                        "当前正文未引用会话基础指令。"
                    }),
                    action(
                        if preview { "返回编辑" } else { "预览" },
                        ctx,
                        Action::Preview,
                    )
                    .is_enabled(self.pending().is_none())
                    .style(ButtonStyle::TextLink),
                )),
            )
            .into()
        };
        let field = if preview {
            text_area(
                &self.prompt_preview().unwrap_or_else(|e| e.to_string()),
                "基础指令预览",
            )
        } else {
            input(
                ctx,
                "新会话基础指令词",
                &session.base_instructions,
                Field::BaseInstructions(id.to_owned()),
                self.writable(),
            )
            .accepts_return(true)
            .vertical_alignment(VerticalAlignment::Stretch)
            .text_wrapping(TextWrapping::Wrap)
            .placeholder_text(bridge::config::BASE_REF)
        };
        Grid::new()
            .rows([AUTO, FILL])
            .row_spacing(8.)
            .children((heading, field.grid_row(1)))
            .into()
    }

    pub(super) fn sources(&self, ctx: &ViewContext<Self>) -> View {
        let sidebar = self.directory(ctx);
        let right: View = if self.current().is_some() {
            let cfg = self.config.as_ref().unwrap();
            let settings = self.settings.as_ref().unwrap();
            let channel = self
                .pending()
                .map(|p| &p.edit)
                .or_else(|| settings.channel(self.selected));
            let (id, group, session) = if let Some(entry) = channel {
                (
                    entry.channel_id.as_str(),
                    self.contact().is_group,
                    &entry.session,
                )
            } else {
                (
                    bridge::config::BRIEFING,
                    true,
                    settings.briefing.as_ref().unwrap(),
                )
            };
            let header = Border::new().content(self.channel_header(ctx));
            if let Some(setup) = self.deletion_view() {
                Grid::new()
                    .rows([AUTO, FILL])
                    .row_spacing(12.)
                    .children((header, Border::new().grid_row(1).content(setup)))
                    .into()
            } else {
                let info: View = if let Some(entry) = channel {
                    StackPanel::new()
                        .spacing(12.)
                        .children((
                            self.access_row(ctx, entry, group),
                            self.conversation_settings(ctx, entry, group),
                        ))
                        .into()
                } else {
                    settings_card(vec![
                        id_row("消息入口 ID", id, ctx),
                        if let Some(native) = self.bindings.get(id) {
                            id_row(&format!("{} 会话 ID", cfg.backend_name()), native, ctx)
                        } else {
                            setting_row(
                                label(format!("{} 会话 ID", cfg.backend_name())),
                                description("首次执行时创建"),
                            )
                            .into()
                        },
                        pair("简报接收组", hint("在「每日简报」设置消息出口")).into(),
                    ])
                    .into()
                };
                let details = if session.enabled {
                    Grid::new()
                        .rows([AUTO, FILL])
                        .row_spacing(12.)
                        .children((
                            Border::new().content(info),
                            Border::new()
                                .grid_row(1)
                                .min_height(150.)
                                .content(self.source_prompt(ctx, id, group, session)),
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
            }
        } else {
            hint("没有匹配的来源").into()
        };
        Grid::new()
            .columns([GridLength::Pixel(224.), FILL])
            .column_spacing(18.)
            .children((sidebar, Border::new().grid_column(1).content(right)))
            .into()
    }
}
