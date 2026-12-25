//! Shared platform & bot access configuration page ("渠道接入").
//! Native WinUI 3 SettingsCard / SettingsExpander layout:
//! - Outside-card 18px section headings per platform (`22px` between sections)
//! - First card holds platform description + live status/action
//! - Grouped settings sit inside collapsed-by-default native `Expander` cards.
use super::*;

fn section_header(name: &str) -> View {
    label(name)
        .font_size(18.)
        .font_weight(FontWeight::SEMI_BOLD)
        .margin(Thickness::new(0., 0., 0., 4.))
        .into()
}

fn section(name: &str, items: Vec<View>) -> View {
    let mut children = Vec::with_capacity(items.len() + 1);
    children.push(section_header(name));
    children.extend(items);
    StackPanel::new().spacing(4.).children(children).into()
}

fn item_card(info: impl Into<View>, control: impl Into<View>) -> View {
    card(setting_row(info, control)).into()
}

fn item_info(name: &str, detail: impl AsRef<str>) -> StackPanel {
    StackPanel::new()
        .spacing(2.)
        .children((label(name), description(detail)))
}

/// Keep WinUI 3 `Expander` headers single-line + ellipsized so `TextWrapping::Wrap`
/// never inflates collapsed Expander height.
fn expander_header(name: &str, summary: impl AsRef<str>) -> StackPanel {
    StackPanel::new()
        .spacing(2.)
        .margin(Thickness::new(0., 8., 0., 8.))
        .children((
            label(name).max_lines(1),
            label(summary)
                .font_size(12.)
                .opacity(0.74)
                .max_lines(1)
                .text_wrapping(TextWrapping::NoWrap)
                .text_trimming(TextTrimming::CharacterEllipsis),
        ))
}

/// Inner rows of an expanded `Expander` separated by native thin card strokes.
fn expander_rows(items: Vec<View>) -> StackPanel {
    let last = items.len().saturating_sub(1);
    let rows = items
        .into_iter()
        .enumerate()
        .map(|(i, item)| {
            View::from(
                Border::new()
                    .border_brush(ThemeBrush::CardStroke)
                    .border_thickness(Thickness::new(0., if i == 0 { 0. } else { 1. }, 0., 0.))
                    .padding(Thickness::new(
                        0.,
                        if i == 0 { 0. } else { 10. },
                        0.,
                        if i == last { 0. } else { 10. },
                    ))
                    .content(item),
            )
        })
        .collect::<Vec<_>>();
    StackPanel::new().children(rows)
}

impl Panel {
    pub(crate) fn channels(&self, ctx: &ViewContext<Self>) -> View {
        let cfg = self.config.as_ref().unwrap();
        let s = self.settings.as_ref().unwrap();
        let sc = &s.config;
        let can = self.writable();
        let accounts = self.outlets(&[&sc.wechat.group_reply_to]);

        // 1. iLink section (1-to-1 per-user paired channels, no shared bot)
        let total = s.channel_count(Platform::ILink, false);
        let names = sc
            .contacts
            .iter()
            .filter(|c| c.channels.iter().any(|ch| ch.platform == Platform::ILink))
            .map(|c| c.name.as_str())
            .collect::<Vec<_>>()
            .join("、");
        let ilink_summary = if total == 0 {
            "尚未接入私聊账号 · 模式：收发 · 在「联系人与会话」扫码新增".into()
        } else {
            format!(
                "{total} 条已接入私聊（{names}） · 模式：{} · 每人独立扫码配对",
                Platform::ILink.access_mode()
            )
        };
        let ilink = section(
            "个人微信 iLink",
            vec![item_card(
                item_info("一对一扫码私聊", ilink_summary)
                    .tooltip("微信官方 Bot API（微信内显示为 clawbot），每人独立扫码配对，无共享机器人。"),
                action("管理联系人与会话", ctx, Action::Page(0)).is_enabled(!self.config_dirty()),
            )],
        );

        // 2. Personal WeChat Bot section
        let n = s.channel_count(Platform::WeChat, false);
        let groups = s.channel_count(Platform::WeChat, true);
        let sdk_nickname = self
            .wechat_nickname
            .as_deref()
            .or_else(|| sc.wechat.display_name());
        let display_nick = sdk_nickname.unwrap_or("未读取");
        let account_folder = desktop::wechat_account_dir(&sc.wechat.account, &cfg.state_dir);
        let qr_file = if !sc.wechat.qr_image.is_empty() {
            cfg.state_dir.join(&sc.wechat.qr_image)
        } else {
            cfg.state_dir.join("wechat-contact-qr.jpg")
        };
        let qr_exists = qr_file.is_file();
        let qr_badge = if qr_exists {
            "已配置"
        } else if sc.wechat.qr_image.is_empty() {
            "未配置"
        } else {
            "文件不存在"
        };

        // 2.1 Overview card with live desktop WeChat client online check on the right
        let client_signal = if self.wechat_online {
            Signal::Ready
        } else {
            Signal::Waiting
        };
        let client_label = if self.wechat_online {
            "微信客户端在线"
        } else {
            "未检测到微信客户端"
        };
        let wechat_overview = item_card(
            item_info(
                "本机微信小号",
                format!(
                    "一台本机微信小号统一承接所有人的转发私聊与群聊 · 当前 {n} 个私聊 · {groups} 个群"
                ),
            ),
            row().spacing(6.).children((
                client_signal.icon(16.),
                label(client_label).tooltip("检测本机是否正在运行 Weixin.exe 或 WeChat.exe"),
                icon_button(
                    Symbol::Refresh,
                    "检测微信客户端在线状态",
                    ctx,
                    Action::CheckWeChat,
                )
                .tooltip("重新检测本机微信客户端是否在线"),
            )),
        );

        // 2.2 Collapsed-by-default Bot account & QR card Expander
        let account_summary = format!(
            "{display_nick} · {} · 二维码{qr_badge}",
            if sc.wechat.account.is_empty() {
                "未设置目录"
            } else {
                sc.wechat.account.as_str()
            }
        );
        let connected_account = row()
            .spacing(8.)
            .children((
                directory::portrait(self.wechat_avatar.as_ref(), display_nick, 28.),
                label(display_nick)
                    .font_weight(FontWeight::SEMI_BOLD)
                    .opacity(if sdk_nickname.is_some() { 0.88 } else { 0.55 }),
            ))
            .tooltip("由微信 SDK 从本地账号自动读取，用于模板中的 <wechat_bot.name> 与 <bot.name>。");

        let wechat_account_expander: View = Expander::new()
            .automation_name("Bot 账户与名片")
            .is_expanded(false)
            .horizontal_alignment(HorizontalAlignment::Stretch)
            .horizontal_content_alignment(HorizontalAlignment::Stretch)
            .header(expander_header("Bot 账户与名片", account_summary))
            .content(expander_rows(vec![
                // 1) WeChat account directory first: connect to the local WeChat Bot
                setting_row(
                    item_info("微信账号目录", "浏览 微信账号目录 来连接到个人微信Bot。"),
                    row().spacing(6.).children((
                        input(
                            ctx,
                            "个微 Bot 账号目录",
                            &sc.wechat.account,
                            Field::WeChatAccount,
                            can,
                        )
                        .width(220.),
                        popout_button("浏览微信账号目录", account_folder.clone(), ctx)
                            .is_enabled(account_folder.is_dir())
                            .tooltip(format!(
                                "在文件资源管理器中浏览：{}",
                                account_folder.display()
                            )),
                    )),
                )
                .into(),
                // 2) Connected account identity (avatar + nickname read via WeChat SDK)
                setting_row(
                    item_info(
                        "已连接的账号",
                        "由微信 SDK 自动读取本机小号的头像与昵称，用于模板中的 <wechat_bot.name> 与 <bot.name>。",
                    ),
                    connected_account,
                )
                .into(),
                // 3) QR code contact card
                setting_row(
                    item_info("二维码名片", "也可以在 iLink 中发送 /bind 自助绑定。"),
                    row().spacing(8.).children((
                        description(qr_badge)
                            .vertical_alignment(VerticalAlignment::Center)
                            .tooltip(qr_file.to_string_lossy().as_ref()),
                        action("设置二维码图片", ctx, Action::PickWeChatQr)
                            .is_enabled(can)
                            .tooltip("选择个人微信小号的二维码名片图片文件"),
                        popout_button("观阅二维码图片", qr_file.clone(), ctx)
                            .is_enabled(qr_exists)
                            .tooltip(if qr_exists {
                                format!("打开观阅二维码：{}", qr_file.display())
                            } else {
                                "尚未找到二维码图片文件".into()
                            }),
                    )),
                )
                .into(),
            ]))
            .into();

        // 2.3 Standalone card: future WeChat Bot send capability switch
        let wechat_send_card = item_card(
            item_info(
                "允许个人微信 Bot 发送消息",
                "当前版本仅支持只读接入，未来版本开放收发开关。",
            ),
            ToggleSwitch::new()
                .automation_name("允许个人微信 Bot 发送消息")
                .min_width(0.)
                .is_enabled(false)
                .is_on(false)
                .on_content("收发".to_owned())
                .off_content("只读".to_owned()),
        );

        // 2.4 Collapsed-by-default WeChat group rules Expander
        let outlet_name = accounts
            .iter()
            .find(|(id, _)| id == &sc.wechat.group_reply_to)
            .map(|(_, name)| name.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or("未指定");
        let group_summary = format!(
            "前缀 {} · 默认回复 {} · {}",
            sc.wechat.group_prefix,
            outlet_name,
            if sc.wechat.prefer_group_sender {
                "优先回复指令发送人"
            } else {
                "统一回复默认出口"
            }
        );
        let group_expander: View = Expander::new()
            .automation_name("微信群聊规则")
            .is_expanded(false)
            .horizontal_alignment(HorizontalAlignment::Stretch)
            .horizontal_content_alignment(HorizontalAlignment::Stretch)
            .header(expander_header("微信群聊规则", group_summary))
            .content(expander_rows(vec![
                setting_row(
                    label("群聊指令前缀"),
                    input(
                        ctx,
                        "群聊指令前缀",
                        &sc.wechat.group_prefix,
                        Field::Prefix,
                        can,
                    )
                    .width(220.)
                    .tooltip("微信群内以此前缀开头的消息会作为指令提交。"),
                )
                .into(),
                setting_row(
                    label("群聊默认回复对象"),
                    choice(
                        ctx,
                        "默认群聊出口",
                        accounts,
                        &sc.wechat.group_reply_to,
                        Field::Outlet,
                        can,
                    )
                    .width(220.),
                )
                .into(),
                setting_row(
                    item_info(
                        "优先回复指令发送人",
                        "群内发送人已绑定 iLink 时，优先通过其 iLink 私聊回复。",
                    ),
                    ToggleSwitch::new()
                        .automation_name("优先回复指令发送人")
                        .min_width(0.)
                        .is_enabled(can)
                        .is_on(sc.wechat.prefer_group_sender)
                        .on_content("开".to_owned())
                        .off_content("关".to_owned())
                        .on_toggled(ctx.callback(|enabled| {
                            Action::Change(Field::PreferSender(enabled), String::new())
                        })),
                )
                .into(),
            ]))
            .into();

        let wechat = section(
            "个人微信 Bot",
            vec![
                wechat_overview,
                wechat_account_expander,
                wechat_send_card,
                group_expander,
            ],
        );

        // 3. WeCom shared Bot section
        let wecom_overview = item_card(
            item_info(
                "共享企微机器人",
                format!(
                    "群聊通过 @机器人 触发 · 当前 {} 个私聊 · {} 个群",
                    s.channel_count(Platform::WeCom, false),
                    s.channel_count(Platform::WeCom, true),
                ),
            ),
            label("已暂停").tooltip("接管测试期间保留原有配置与凭据。"),
        );
        let wecom_account_expander: View = Expander::new()
            .automation_name("企微 Bot 账户")
            .is_expanded(false)
            .horizontal_alignment(HorizontalAlignment::Stretch)
            .horizontal_content_alignment(HorizontalAlignment::Stretch)
            .header(expander_header(
                "Bot 账户",
                sc.wecom.display_name().unwrap_or("未设置机器人名称"),
            ))
            .content(expander_rows(vec![
                setting_row(
                    item_info("机器人名称", "用于提示词模板中的 <bot.name>。"),
                    input(ctx, "企微 Bot 名称", &sc.wecom.name, Field::WeComName, can)
                        .width(220.)
                        .placeholder_text("例如：企微助手"),
                )
                .into(),
            ]))
            .into();
        let wecom = section("企业微信 Bot", vec![wecom_overview, wecom_account_expander]);

        scroll(
            StackPanel::new()
                .spacing(22.)
                .children((ilink, wechat, wecom)),
        )
    }
}
