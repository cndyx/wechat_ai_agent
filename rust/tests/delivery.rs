use bridge::config::Config;
use bridge::delivery::{
    ImageDedup, Kind, Status, briefing, channel_text, ilink_receipt, plan, split_text,
};
use bridge::templates::Templates;
use serde_json::{Value, json};
use std::path::Path;

const ORIGIN: &str = "ilink:demo:peer";
const OTHER: &str = "ilink:other:peer";

fn config() -> Config {
    Config::parse(
        r#"
account: demo
personal_wechat_send: false
sources:
  - {id: "ilink:demo:peer", label: 甲 iLink, ilink_account: demo}
  - {id: "ilink:other:peer", label: 乙 iLink, ilink_account: other}
  - {id: wxid_2, label: 乙, materials_to: "ilink:other:peer"}
  - {id: "wecom:group:team", label: 测试群}
daily_briefing:
  recipients: ["ilink:demo:peer","ilink:other:peer"]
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
        "处理完成\n[[FILE:C:/资料/发货单.pdf]]\n[[FILE:C:/图.JPG]]\n[[CC:乙]]请复核[[/CC]]",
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
fn local_images_and_output_citations_only() {
    let text = r#":codex-file-citation{path="Z:/a.pdf" purpose="output"} [[FILE:Z:/a.pdf]]
![预览](C:/发货%20(1).PNG "图片")
![图片](<Z:/其他 图片.webp>)
![在线](https://example.invalid/a.png) [文档](Z:/资料.pdf)
:codex-file-citation{path="Z:/资料/来源.xlsx" purpose="source"}"#;
    let result = plan(&config(), ORIGIN, "origin", text);
    assert!(result.errors.is_empty());
    assert_eq!(result.deliveries.len(), 4);
    assert!(result.deliveries[0].content.starts_with("![在线]"));
    assert!(result.deliveries[0].content.contains("来源.xlsx"));
    assert_eq!(result.deliveries[1].content, "Z:/a.pdf");
    assert_eq!(result.deliveries[2].content, "C:/发货 (1).PNG");
    assert_eq!(result.deliveries[3].content, "Z:/其他 图片.webp");
}

#[test]
fn channel_citations_use_the_template_and_keep_code_examples_literal() {
    let mut cfg = config();
    let marker = r#":codex-file-citation{path="Z:\tmp\清单{新版}.xlsx" purpose="source" sheet="物料" range="B3:C4"}"#;
    let original = format!("见{marker}，语法 `{marker}`。");
    let defaults = Templates::from_config(&cfg).unwrap();
    assert_eq!(
        channel_text(&original, &defaults).unwrap(),
        format!("见（来源：清单{{新版}}.xlsx · 物料 · B3:C4），语法 `{marker}`。")
    );
    cfg.added_prompts
        .insert("file_citation".into(), "[<file.reference>]".into());
    let custom = Templates::from_config(&cfg).unwrap();
    assert_eq!(
        channel_text(marker, &custom).unwrap(),
        "[清单{新版}.xlsx · 物料 · B3:C4]"
    );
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
        plan(&cfg, ORIGIN, "thread", " [[NO_REPLY]] ")
            .deliveries
            .is_empty()
    );
    let cc = plan(
        &cfg,
        "wecom:group:team",
        "thread",
        "[[NO_REPLY]]\n[[CC:乙]]抄送文字[[/CC]]",
    );
    assert_eq!(cc.deliveries.len(), 1);
    assert_eq!(cc.deliveries[0].target, OTHER);
    let file = plan(
        &cfg,
        "wecom:group:team",
        "thread",
        "正文[[FILE:C:/私人资料.pdf]]",
    );
    assert_eq!(file.deliveries[0].content, "正文");
    assert_eq!(file.errors.len(), 1);
}

#[test]
fn copies_choose_the_first_ilink_only_when_the_person_is_the_same() {
    let mut cfg = config();
    cfg.sources[0].label = "乙 iLink".into();
    cfg.sources[0].person_id = "person-one".into();
    cfg.sources[1].person_id = "person-one".into();
    cfg.sources.swap(0, 1);
    cfg.sources[0].codex_enabled = Some(false);
    let copy = |cfg: &Config| plan(cfg, ORIGIN, "thread", "[[CC:乙]]正文[[/CC]]");
    let sent = copy(&cfg);
    assert_eq!(sent.deliveries.len(), 1);
    assert_eq!(sent.deliveries[0].target, OTHER);
    cfg.sources[0].notifications_enabled = Some(false);
    assert_eq!(copy(&cfg).deliveries[0].target, ORIGIN);
    cfg.sources[1].person_id = "person-two".into();
    let conflict = copy(&cfg);
    assert_eq!(conflict.errors.len(), 1);
    assert!(conflict.deliveries.is_empty());
}

#[test]
fn muted_outlet_keeps_normal_replies_but_receives_no_copies_or_briefings() {
    let mut cfg = config();
    cfg.sources[1].notifications_enabled = Some(false);
    let reply = plan(
        &cfg,
        OTHER,
        "thread",
        "答复[[CC:乙]]私密[[/CC]][[CC:甲]]可发[[/CC]]",
    );
    assert_eq!(reply.deliveries.len(), 2);
    assert_eq!(reply.deliveries[0].kind, Kind::Reply);
    assert_eq!(reply.deliveries[0].target, OTHER);
    assert_eq!(reply.deliveries[1].target, ORIGIN);
    assert_eq!(reply.errors, ["乙 已关闭通知和抄送"]);
    assert!(!serde_json::to_string(&reply).unwrap().contains("私密"));
    let report = briefing(&cfg, "thread", "简报");
    assert_eq!(report.deliveries.len(), 1);
    assert_eq!(report.deliveries[0].target, ORIGIN);
    assert_eq!(report.errors, reply.errors);
}

#[test]
fn exact_unique_name_with_aliases_but_no_guessing() {
    let mut cfg = config();
    let recipient = cfg.sources.iter_mut().find(|s| s.id == OTHER).unwrap();
    recipient.label = "姓名乙 iLink".into();
    let output = "[[CC:乙]]仅个人微信名称[[/CC]][[CC:姓名乙]]iLink 名称[[/CC]]";
    let copies = plan(&cfg, ORIGIN, "origin", output);
    assert!(copies.errors.is_empty());
    assert_eq!(copies.deliveries.len(), 2);
    assert!(copies.deliveries.iter().all(|d| d.target == OTHER));
    cfg.sources[0].label = "乙 iLink".into();
    let failed = plan(
        &cfg,
        ORIGIN,
        "origin",
        "正文[[CC:乙]]同名内容[[/CC]][[CC:姓名]]禁止部分匹配[[/CC]]",
    );
    assert_eq!(failed.deliveries.len(), 1);
    assert_eq!(failed.deliveries[0].content, "正文");
    assert_eq!(failed.errors.len(), 2);
    assert!(!serde_json::to_string(&failed).unwrap().contains("同名内容"));
}

#[test]
fn code_examples_never_become_delivery_actions() {
    let examples = [
        "示例 `[[CC:乙]]示例内容[[/CC]]` 和 `[[FILE:C:/文档.pdf]]`",
        "使用 ```[[CC:乙]]`[[/CC]]```",
        "```text\n[[CC:乙]]示例内容[[/CC]]\n[[FILE:C:/文档.pdf]]\n```",
        "> ~~~\n> [[CC:乙]]内容[[/CC]]\n> ~~~",
        "缩进代码\n    [[FILE:C:/资料.zip]]",
    ];
    for sample in examples {
        let reply = plan(
            &config(),
            ORIGIN,
            "origin",
            &format!("{sample}\n[[CC:乙]]真实抄送[[/CC]]"),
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
        "总结[[CC:乙]]秘密[[CC:甲]]嵌套[[/CC]][[/CC]][[CC:乙]]正常[[/CC]][[CC:甲]]未结束",
    );
    assert_eq!(reply.errors.len(), 2);
    assert_eq!(reply.deliveries.len(), 2);
    assert_eq!(reply.deliveries[0].content, "总结");
    assert_eq!(reply.deliveries[1].content, "正常");
    let broken = plan(
        &config(),
        ORIGIN,
        "origin",
        "正文[[CC:乙]] [[/CC]][[CC:]]秘密[[/CC]]",
    );
    assert_eq!(broken.errors.len(), 2);
    assert_eq!(broken.deliveries.len(), 1);
    assert_eq!(broken.deliveries[0].content, "正文");
}

#[test]
fn briefing_only_copies_once_to_each_configured_target() {
    let report = briefing(
        &config(),
        "daily-thread",
        "今日简报\n[[CC:甲]]额外动作[[/CC]]",
    );
    assert_eq!(report.deliveries.len(), 2);
    for (delivery, target) in report.deliveries.iter().zip([ORIGIN, OTHER]) {
        assert_eq!(delivery.kind, Kind::Briefing);
        assert_eq!(delivery.target, target);
        assert_eq!(delivery.source_session_id.as_deref(), Some("daily-thread"));
        assert_eq!(delivery.content, "今日简报");
    }
    let empty = briefing(&config(), "daily-thread", "[[NO_REPLY]]");
    assert!(empty.deliveries.is_empty());
    assert!(!empty.errors.is_empty());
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
