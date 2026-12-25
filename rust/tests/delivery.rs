use bridge::config::Config;
use bridge::delivery::{ImageDedup, Kind, Status, ilink_receipt, plan, plan_virtual, split_text};
use bridge::model::{VIRTUAL_BRIEFING, VIRTUAL_SELF_OPS};
use serde_json::{Value, json};
use std::path::Path;

const ORIGIN: &str = "ilink:demo:peer";
const OTHER: &str = "ilink:other:peer";

fn config() -> Config {
    Config::parse(
        r#"
wechat:
  account: wxid_host
contacts:
  - id: person-jia
    name: 甲
    kind: person
    channels:
      - { id: "ilink:demo:peer", platform: ilink }
  - id: person-yi
    name: 乙
    kind: person
    channels:
      - { id: "ilink:other:peer", platform: ilink }
      - { id: "wxid_2", platform: wechat, session: { enabled: false }, merge_enabled: true, merge_into: "ilink:other:peer", notifications: false }
  - id: group-team
    name: 测试群
    kind: group
    channels:
      - { id: "wecom:group:team", platform: wecom }
virtual_channels:
  - id: virtual:briefing
    name: 每日简报
    trigger: { kind: daily, time: "21:00" }
    cc_to: "ilink:other:peer"
  - id: virtual:self-ops
    name: Bridge 自我运维
    trigger: { kind: health, interval_minutes: 30, cooldown_minutes: 30 }
    cc_to: "ilink:demo:peer"
    session: { enabled: true }
"#,
        Path::new("."),
    )
    .unwrap()
}

#[test]
fn reply_and_copies_have_separate_targets_and_only_copies_reference_origin() {
    let reply = plan(
        &config(),
        ORIGIN,
        "thread-at-send",
        "处理完成\n<bridge:file path=\"C:/资料/发货单.pdf\"/>\n<bridge:file path=\"C:/图.JPG\"/>\n<bridge:cc to=\"乙\">请复核</bridge:cc>",
    );
    assert!(reply.errors.is_empty());
    let items = &reply.deliveries;
    assert_eq!(
        items.iter().map(|d| d.kind).collect::<Vec<_>>(),
        [Kind::Reply, Kind::File, Kind::Image, Kind::Copy]
    );
    assert!(
        items[0..3]
            .iter()
            .all(|d| d.target == ORIGIN && d.source_session_id.is_none())
    );
    assert_eq!(items[0].content, "处理完成");
    assert_eq!(items[1].content, "C:/资料/发货单.pdf");
    assert_eq!(items[2].content, "C:/图.JPG");
    assert_eq!(items[3].content, "请复核");
    assert_eq!(items[3].recipient, "乙");
    assert_eq!(items[3].target, OTHER);
    assert_eq!(
        items[3].source_session_id.as_deref(),
        Some("thread-at-send")
    );
}

#[test]
fn local_images_and_explicit_file_markers_only() {
    let text = r#"<bridge:file path="Z:/a.pdf"/>
![预览](C:/发货%20(1).PNG "图片")
![图片](<Z:/其他 图片.webp>)
![在线](https://example.invalid/a.png) [文档](Z:/资料.pdf)
:codex-file-citation{path="Z:/ignored.pdf" purpose="output"}"#;
    let result = plan(&config(), ORIGIN, "origin", text);
    assert!(result.errors.is_empty());
    assert_eq!(result.deliveries.len(), 4);
    assert!(result.deliveries[0].content.starts_with("![在线]"));
    assert!(result.deliveries[0].content.contains(":codex-file-citation{"));
    assert_eq!(result.deliveries[1].content, "Z:/a.pdf");
    assert_eq!(result.deliveries[2].content, "C:/发货 (1).PNG");
    assert_eq!(result.deliveries[3].content, "Z:/其他 图片.webp");
}

#[test]
fn split_text_preserves_utf8_and_bounds_each_message() {
    let text = "甲🙂abc\n乙".repeat(400);
    for limit in [4, 5, 1800] {
        let parts = split_text(&text, limit);
        assert!(parts.iter().all(|s| !s.is_empty() && s.len() <= limit));
        assert_eq!(parts.concat(), text);
    }
    assert!(split_text("", 1800).is_empty());
}

#[test]
fn no_reply_does_not_create_a_message_or_suppress_an_explicit_copy() {
    let cfg = config();
    assert!(
        plan(&cfg, ORIGIN, "thread", " <bridge:no_reply/> ")
            .deliveries
            .is_empty()
    );
    let cc = plan(
        &cfg,
        "wecom:group:team",
        "thread",
        "<bridge:no_reply/>\n<bridge:cc to=\"乙\">抄送文字</bridge:cc>",
    );
    assert_eq!(cc.deliveries.len(), 1);
    assert_eq!(cc.deliveries[0].target, OTHER);
    let file = plan(
        &cfg,
        "wecom:group:team",
        "thread",
        "正文<bridge:file path=\"C:/私人资料.pdf\"/>",
    );
    assert_eq!(file.deliveries[0].content, "正文");
    assert_eq!(file.errors.len(), 1);
}

#[test]
fn copies_deliver_to_all_enabled_notification_targets_of_contact() {
    let mut cfg = config();
    // Add a second writable channel (WeCom) on the same Contact "乙".
    cfg.contacts[1].channels.push(bridge::model::Channel {
        id: "wecom:yi".into(),
        platform: bridge::model::Platform::WeCom,
        ..Default::default()
    });
    let copy = |cfg: &Config| {
        plan(
            cfg,
            ORIGIN,
            "thread",
            "<bridge:cc to=\"乙\">正文</bridge:cc>",
        )
    };
    let both = copy(&cfg);
    assert!(both.errors.is_empty());
    assert_eq!(
        both.deliveries
            .iter()
            .map(|d| d.target.as_str())
            .collect::<Vec<_>>(),
        [OTHER, "wecom:yi"]
    );
    // Muting the first channel still delivers to the remaining enabled notification channel.
    cfg.channel_mut(OTHER).unwrap().notifications = false;
    let remaining = copy(&cfg);
    assert_eq!(remaining.deliveries.len(), 1);
    assert_eq!(remaining.deliveries[0].target, "wecom:yi");

    // Duplicate contact names must error rather than guessing.
    cfg.contacts[0].name = "乙".into();
    let conflict = copy(&cfg);
    assert_eq!(conflict.errors.len(), 1);
    assert!(conflict.deliveries.is_empty());
}

#[test]
fn muted_outlet_keeps_normal_replies_but_receives_no_copies_or_briefings() {
    let mut cfg = config();
    cfg.channel_mut(OTHER).unwrap().notifications = false;
    let reply = plan(
        &cfg,
        OTHER,
        "thread",
        "答复<bridge:cc to=\"乙\">私密</bridge:cc><bridge:cc to=\"甲\">可发</bridge:cc>",
    );
    assert_eq!(reply.deliveries.len(), 2);
    assert_eq!(reply.deliveries[0].kind, Kind::Reply);
    assert_eq!(reply.deliveries[0].target, OTHER);
    assert_eq!(reply.deliveries[1].target, ORIGIN);
    assert_eq!(reply.errors, ["乙 已关闭通知和抄送"]);
    assert!(!serde_json::to_string(&reply).unwrap().contains("私密"));
    let vc = cfg.virtual_channel(VIRTUAL_BRIEFING).unwrap();
    let report = plan_virtual(&cfg, vc, "thread", "简报");
    assert!(report.deliveries.is_empty());
    assert_eq!(report.errors, reply.errors);
}

#[test]
fn exact_unique_contact_name_no_partial_or_duplicate_guessing() {
    let mut cfg = config();
    cfg.contacts[0].name = "乙".into();
    let failed = plan(
        &cfg,
        ORIGIN,
        "origin",
        "正文<bridge:cc to=\"乙\">同名内容</bridge:cc><bridge:cc to=\"测\">禁止部分匹配</bridge:cc>",
    );
    assert_eq!(failed.deliveries.len(), 1);
    assert_eq!(failed.deliveries[0].content, "正文");
    assert_eq!(failed.errors.len(), 2);
    assert!(!serde_json::to_string(&failed).unwrap().contains("同名内容"));
}

#[test]
fn code_examples_never_become_delivery_actions() {
    let examples = [
        r#"示例 `<bridge:cc to="乙">示例内容</bridge:cc>` 和 `<bridge:file path="C:/文档.pdf"/>`"#,
        r#"使用 ```<bridge:cc to="乙">`</bridge:cc>```"#,
        "```text\n<bridge:cc to=\"乙\">示例内容</bridge:cc>\n<bridge:file path=\"C:/文档.pdf\"/>\n```",
        "> ~~~\n> <bridge:cc to=\"乙\">内容</bridge:cc>\n> ~~~",
        "缩进代码\n    <bridge:file path=\"C:/资料.zip\"/>",
    ];
    for sample in examples {
        let reply = plan(
            &config(),
            ORIGIN,
            "origin",
            &format!("{sample}\n<bridge:cc to=\"乙\">真实抄送</bridge:cc>"),
        );
        assert!(reply.errors.is_empty(), "{sample}");
        assert_eq!(reply.deliveries.len(), 2, "{sample}");
        assert_eq!(reply.deliveries[0].content, sample);
        assert_eq!(reply.deliveries[1].content, "真实抄送");
    }
}

#[test]
fn invalid_or_nested_copies_do_not_leak_content() {
    let reply = plan(
        &config(),
        ORIGIN,
        "origin",
        "总结<bridge:cc to=\"乙\">秘密<bridge:cc to=\"甲\">嵌套</bridge:cc></bridge:cc><bridge:cc to=\"乙\">正常</bridge:cc><bridge:cc to=\"甲\">未结束",
    );
    assert_eq!(reply.errors.len(), 2);
    assert_eq!(reply.deliveries.len(), 2);
    assert_eq!(reply.deliveries[0].content, "总结");
    assert_eq!(reply.deliveries[1].content, "正常");
    let broken = plan(
        &config(),
        ORIGIN,
        "origin",
        "正文<bridge:cc to=\"乙\"> </bridge:cc><bridge:cc to=\"\">秘密</bridge:cc>",
    );
    assert_eq!(broken.errors.len(), 2);
    assert_eq!(broken.deliveries.len(), 1);
    assert_eq!(broken.deliveries[0].content, "正文");
}

#[test]
fn virtual_channels_have_no_reply_target_and_deliver_only_single_cc_or_explicit_cc() {
    let cfg = config();
    let briefing = cfg.virtual_channel(VIRTUAL_BRIEFING).unwrap();
    let single = plan_virtual(&cfg, briefing, "daily-thread", "今日简报");
    assert_eq!(single.deliveries.len(), 1);
    assert_eq!(single.deliveries[0].kind, Kind::Copy);
    assert_eq!(single.deliveries[0].target, OTHER);
    assert_eq!(single.deliveries[0].recipient, "乙");
    assert_eq!(
        single.deliveries[0].source_session_id.as_deref(),
        Some("daily-thread")
    );
    assert_eq!(single.deliveries[0].content, "今日简报");

    // Explicit <bridge:cc ...> overrides auto-CC and leaves main text unsent (no reply peer).
    let ops = cfg.virtual_channel(VIRTUAL_SELF_OPS).unwrap();
    let explicit = plan_virtual(
        &cfg,
        ops,
        "ops-thread",
        "内部排查笔记（不发给用户）\n<bridge:cc to=\"甲\">iLink 连续异常</bridge:cc>",
    );
    assert_eq!(explicit.deliveries.len(), 1);
    assert_eq!(explicit.deliveries[0].kind, Kind::Copy);
    assert_eq!(explicit.deliveries[0].target, ORIGIN);
    assert_eq!(explicit.deliveries[0].content, "iLink 连续异常");

    // Healthy patrol with <bridge:no_reply/> produces zero deliveries and zero errors.
    let quiet = plan_virtual(&cfg, ops, "ops-thread", "<bridge:no_reply/>");
    assert!(quiet.deliveries.is_empty());
    assert!(quiet.errors.is_empty());
}

#[test]
fn ilink_http_ok_does_not_override_rejection_or_expose_payload() {
    let receipt = ilink_receipt(
        200,
        &json!({
            "ret":-1,"errcode":"-14",
            "errmsg":"发送超限\nprivate-token peer body=原消息 https://example.invalid"
        }),
        &["private-token", "peer"],
    );
    assert_eq!(receipt.status, Status::Failed);
    assert_eq!(receipt.ret, Some(-1));
    assert_eq!(receipt.errcode, Some(-14));
    assert!(receipt.error.starts_with("发送超限"));
    for hidden in ["private-token", "peer", "原消息", "example.invalid", "\n"] {
        assert!(!receipt.error.contains(hidden));
    }
    let timeout = ilink_receipt(
        403,
        &json!({"errcode":40301,"err_msg":"会话过期 context_token=private"}),
        &[],
    );
    assert_eq!(timeout.status, Status::Unknown);
    assert!(!timeout.error.contains("private"));
    for body in [
        Value::Null,
        json!([]),
        json!({"errcode":false}),
        json!({"ret":"X"}),
    ] {
        assert_eq!(ilink_receipt(200, &body, &[]).status, Status::Unknown);
    }
    assert_eq!(
        ilink_receipt(200, &json!({"ret":0,"errcode":"0"}), &[]).status,
        Status::Sent
    );
}

#[test]
fn images_deduplicate_only_after_confirmation_for_this_recipient_and_reply() {
    let mut images = ImageDedup::default();
    let photo = b"photo bytes";
    let digest = images.pending(ORIGIN, photo).unwrap();
    for status in [Status::Failed, Status::Unknown] {
        images.record(ORIGIN, digest, status);
        assert!(images.pending(ORIGIN, photo).is_some());
    }
    images.record(ORIGIN, digest, Status::Sent);
    assert!(images.pending(ORIGIN, photo).is_none());
    assert!(images.pending(ORIGIN, b"new photo").is_some());
    assert!(images.pending(OTHER, photo).is_some());
    assert!(ImageDedup::default().pending(ORIGIN, photo).is_some());
}
