//! Dedicated model, backend, reasoning effort, and quota/usage page ("模型与消耗").
use super::*;
use bridge::codex_client::{RateLimitWindow, RateLimits};
use chrono::{DateTime, FixedOffset};

fn format_window_name(mins: u64, fallback: &str) -> String {
    if mins == 0 {
        fallback.into()
    } else if mins.is_multiple_of(1440) {
        format!("{} 天窗口", mins / 1440)
    } else if mins.is_multiple_of(60) {
        format!("{} 小时窗口", mins / 60)
    } else {
        format!("{mins} 分钟窗口")
    }
}

fn format_reset(ts: Option<i64>) -> String {
    let Some(epoch) = ts else {
        return String::new();
    };
    let tz = FixedOffset::east_opt(8 * 3600).unwrap();
    DateTime::from_timestamp(epoch, 0)
        .map(|dt| format!(" · 重置时间 {}", dt.with_timezone(&tz).format("%m-%d %H:%M")))
        .unwrap_or_default()
}

fn quota_card(fallback_name: &str, win: &RateLimitWindow) -> View {
    let used = win.used_percent.clamp(0., 100.);
    let remaining = (100. - used).max(0.);
    let title_text = format_window_name(win.window_duration_mins, fallback_name);
    let detail = format!(
        "已用 {:.0}% · 剩余 {:.0}%{}",
        used,
        remaining,
        format_reset(win.resets_at)
    );
    let signal = if used >= 90. {
        Signal::Waiting
    } else {
        Signal::Ready
    };
    card(setting_row(
        StackPanel::new()
            .spacing(2.)
            .children((label(title_text), description(detail))),
        row().spacing(6.).children((
            signal.icon(16.),
            label(format!("剩余 {:.0}%", remaining)),
        )),
    ))
    .into()
}

fn effort_options() -> Vec<(String, String)> {
    vec![
        (String::new(), "跟随 CLI 默认".into()),
        ("low".into(), "低（low）".into()),
        ("medium".into(), "中（medium）".into()),
        ("high".into(), "高（high）".into()),
        ("xhigh".into(), "极高（xhigh）".into()),
    ]
}

fn backend_options() -> Vec<(String, String)> {
    vec![
        ("codex".into(), "Codex".into()),
        ("opencode".into(), "OpenCode".into()),
    ]
}

fn section_heading(name: &str) -> View {
    label(name)
        .font_size(18.)
        .font_weight(FontWeight::SEMI_BOLD)
        .margin(Thickness::new(0., 0., 0., 4.))
        .into()
}

fn section(name: &str, items: Vec<View>) -> View {
    let mut children = Vec::with_capacity(items.len() + 1);
    children.push(section_heading(name));
    children.extend(items);
    StackPanel::new().spacing(4.).children(children).into()
}

fn quota_items(
    backend: &str,
    rate_limits: Option<&RateLimits>,
    probed: bool,
    can_probe: bool,
    ctx: &ViewContext<Panel>,
) -> Vec<View> {
    if backend != "codex" {
        return vec![
            card(setting_row(
                StackPanel::new().spacing(2.).children((
                    label("额度与消耗"),
                    description("OpenCode 后端暂未接入统一额度与 Token 消耗统计，后续按量 API 将在此汇总用量与费用入口。"),
                )),
                label("暂未接入"),
            ))
            .into(),
        ];
    }
    if let Some(limits) = rate_limits {
        let mut cards = Vec::new();
        if let Some(primary) = &limits.primary {
            cards.push(quota_card("主额度窗口", primary));
        }
        if let Some(secondary) = &limits.secondary {
            cards.push(quota_card("周期额度窗口", secondary));
        }
        if !cards.is_empty() {
            return cards;
        }
    }
    let detail = if !can_probe {
        "离线预览模式未连接本机 Codex CLI；以服务模式打开后可经 account/rateLimits/read 实时查询，后续按量 API 也将在此统计 Token 与费用。"
    } else if probed {
        "本机 Codex CLI 当前未返回额度信息（API Key 按量计费或当前版本不支持 account/rateLimits/read）。"
    } else {
        "点击右侧按钮从本机 Codex CLI 查询当前模型列表与额度使用情况。"
    };
    vec![
        card(setting_row(
            StackPanel::new()
                .spacing(2.)
                .children((label("Codex 额度与消耗"), description(detail))),
            action("查询额度", ctx, Action::LoadModels).is_enabled(can_probe),
        ))
        .into(),
    ]
}

impl Panel {
    pub(crate) fn model_page(&self, ctx: &ViewContext<Self>) -> View {
        let sc = &self.settings.as_ref().unwrap().config;
        let can = self.writable();
        let can_probe = self.runtime.is_some();
        let can_probe_quota = self.runtime.is_some() && sc.backend == "codex";

        let mut model_options = vec![(String::new(), "跟随 CLI 默认".to_string())];
        for m in self.models.iter().chain(std::iter::once(&sc.model)) {
            if !options_contains(&model_options, m) {
                model_options.push((m.clone(), m.clone()));
            }
        }

        let inference = section(
            "后端与模型",
            vec![
                card(setting_row(
                    StackPanel::new().spacing(2.).children((
                        label("模型后端"),
                        description("切换 Codex / OpenCode 将在重启服务后重置旧后端的会话绑定。"),
                    )),
                    choice(ctx, "模型后端", backend_options(), &sc.backend, Field::Backend, can)
                        .width(220.),
                ))
                .into(),
                card(setting_row(
                    StackPanel::new().spacing(2.).children((
                        label("默认模型"),
                        description(if self.runtime.is_some() {
                            "可留空以跟随本机 CLI 默认模型，或从本机 CLI 刷新可选列表。"
                        } else {
                            "离线预览 · 可在配置文件中预设默认模型。"
                        }),
                    )),
                    row().spacing(6.).children((
                        choice(ctx, "默认模型", model_options, &sc.model, Field::Model, can)
                            .width(220.),
                        action("刷新模型", ctx, Action::LoadModels)
                            .is_enabled(can_probe)
                            .tooltip("调用本机模型后端 CLI 查询可用模型列表"),
                    )),
                ))
                .into(),
                card(setting_row(
                    StackPanel::new().spacing(2.).children((
                        label("推理强度"),
                        description("控制每轮推理投入的思考深度（Codex 通过 turn/start effort 传递）。"),
                    )),
                    choice(
                        ctx,
                        "推理强度",
                        effort_options(),
                        &sc.reasoning_effort,
                        Field::Effort,
                        can,
                    )
                    .width(220.),
                ))
                .into(),
            ],
        );

        let quota = section(
            "额度与消耗",
            quota_items(
                &sc.backend,
                self.rate_limits.as_ref(),
                self.model_probed,
                can_probe_quota,
                ctx,
            ),
        );

        scroll(StackPanel::new().spacing(22.).children((inference, quota)))
    }
}

fn options_contains(options: &[(String, String)], key: &str) -> bool {
    options.iter().any(|(k, _)| k == key)
}
