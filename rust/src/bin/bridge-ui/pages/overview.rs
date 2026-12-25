//! Service overview and model selector bar.
use super::*;

impl Panel {
    pub(crate) fn overview(&self, ctx: &ViewContext<Self>) -> View {
        let cfg = self.config.as_ref().unwrap();
        let s = self.settings.as_ref().unwrap();
        let total = s.channel_count(Platform::ILink, false);
        let private = s.channel_count(Platform::WeChat, false);
        let groups = s.channel_count(Platform::WeChat, true);
        let chats = s.config.contacts.iter().filter(|c| c.is_group()).count();
        let people = s.config.contacts.len() - chats;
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
        let (resolved_model, resolved_effort) = cfg.resolve_model(None);
        let model = if resolved_model.is_empty() {
            "CLI 默认"
        } else {
            resolved_model
        };
        let tier_tag = if cfg.default_tier.is_empty() {
            String::new()
        } else {
            format!(" · 默认档位 {}", cfg.default_tier)
        };
        let effort = if resolved_effort.is_empty() {
            String::new()
        } else {
            format!(" · 推理 {resolved_effort}")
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
                format!("{}  ·  {model}{tier_tag}{effort}{pid}", cfg.backend_name()),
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
                            Platform::WeChat.access_mode()
                        )
                    } else {
                        "监听尚未就绪".into()
                    },
                ),
            ));
        let active_virtual = cfg
            .virtual_channels
            .iter()
            .filter(|vc| vc.session.enabled)
            .count();
        let virtual_summary = card(setting_row(
            StackPanel::new().spacing(3.).children((
                title("虚拟会话调度"),
                description(format!(
                    "{active_virtual} / {} 项已启用（定时简报与自我运维随主服务自动调度）",
                    cfg.virtual_channels.len()
                )),
            )),
            action("管理虚拟会话", ctx, Action::Page(VIRTUAL)),
        ));
        let sources = card(setting_row(
            StackPanel::new().spacing(3.).children((
                title("联系人与会话"),
                description(format!(
                    "{people} 人 · {chats} 个群 · {} 个已绑定会话",
                    self.bindings
                        .keys()
                        .filter(|id| !id.starts_with("virtual:"))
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
                    .children((channels, connections)),
                sources,
                virtual_summary,
                dirs,
            )),
        )
    }
}
