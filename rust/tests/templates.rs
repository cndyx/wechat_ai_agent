use bridge::{
    config::{BASE_REF, Config, Source},
    message::{Message, MessageItem as Item, Quote},
    session::Batch,
    templates::{DEFAULTS, Templates},
};
use serde_json::{Value, json};
use std::{collections::BTreeMap, path::Path};

fn image(path: &str) -> Item {
    Item::Image {
        path: path.into(),
        quality: "原图".into(),
    }
}
fn text(body: &str) -> Message {
    Message::text("event", "ilink:demo:peer", "peer", body)
}
fn templates() -> Templates {
    Templates::new(&BTreeMap::new()).unwrap()
}

#[test]
fn defaults_are_valid_and_commands_keep_literal_roles() {
    let all = serde_yaml_ng::from_str(DEFAULTS).unwrap();
    let t = Templates::new(&all).unwrap();
    assert_eq!(t.len(), 85);
    assert_eq!(t.catalog().len(), 85);
    for (group, count) in [("对话", 18), ("提示词", 35), ("菜单", 32)] {
        assert_eq!(t.catalog().iter().filter(|r| r.0 == group).count(), count);
    }
    assert!(
        t.render("command_help", &[])
            .unwrap()
            .contains("<role.private>")
    );
    for name in [
        "ilink_reply",
        "cc_message",
        "daily_report",
        "idle_request",
        "material",
    ] {
        assert!(Templates::new(&BTreeMap::from([(name.into(), "漏掉正文".into())])).is_err());
    }
}

#[test]
fn absent_optional_data_leaves_only_the_request() {
    let batch = Batch {
        request: Some(text("明天发货吗？")),
        ..Default::default()
    };
    let input = templates().render_batch(&batch, false).unwrap();
    assert_eq!(input.prompt, "明天发货吗？");
    assert!(input.images.is_empty());
}

#[test]
fn empty_json_option_preserves_types_when_disabled_across_all_templates() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    cfg.added_prompts
        .insert("omit_empty_json".into(), "false".into());
    let t = Templates::from_config(&cfg).unwrap();
    assert_eq!(t.catalog().len(), 85);
    let batch = Batch {
        request: Some(text("确认")),
        ..Default::default()
    };
    let private = t.render_batch(&batch, false).unwrap().prompt;
    assert_eq!(
        private,
        "确认\n\n{\"用户引用内容\":null}\n{\"用户预先发送的资料\":[]}"
    );
    let group = t.render_batch(&batch, true).unwrap().prompt;
    assert!(group.starts_with("{\"群聊消息队列\":[]}\n{\"用户引用内容\":null}"));
    cfg.added_prompts
        .insert("omit_empty_json".into(), "maybe".into());
    assert!(Templates::from_config(&cfg).is_err());
}

#[test]
fn empty_json_compacts_nested_structures_without_dropping_zero_false_or_message_text() {
    let body = r#"<request.content>
{"引用":{"原文":<request.quote>},"资料":<session.pending_materials>,"标志":[0,false,null,{},[],""]}
{"可选信息":{"时间":<request.time>}}"#;
    let mut values = BTreeMap::from([("private_request".into(), body.to_string())]);
    let batch = Batch {
        request: Some(text(r#"{"原文":null,"字面量":"<request.quote>"}"#)),
        ..Default::default()
    };
    let msg = Templates::new(&values)
        .unwrap()
        .render_batch(&batch, false)
        .unwrap();
    assert_eq!(
        msg.prompt,
        r#"{"原文":null,"字面量":"<request.quote>"}
{"标志":[0,false]}"#
    );
    values.insert("ilink_reply".into(), r#"{"回复":<reply.content>}"#.into());
    let t = Templates::new(&values).unwrap();
    assert_eq!(
        t.render("ilink_reply", &[("reply.content", "")]).unwrap(),
        ""
    );
    assert_eq!(
        t.render("ilink_reply", &[("reply.content", "[]")]).unwrap(),
        r#"{"回复":"[]"}"#
    );
}
#[test]
fn quoted_material_text_never_becomes_a_template_or_instruction() {
    let mut request = text("核对 <material.content>，别下单。");
    request.quote = Some(Quote {
        content: "旧消息\n\"货物\"".into(),
        source_session_id: Some("saved-id".into()),
        ..Default::default()
    });
    let mut file = text("文件");
    file.items = vec![Item::File {
        display_name: "原名.pdf".into(),
        path: r"C:\文件夹\0.pdf".into(),
    }];
    let inputs = Batch {
        request: Some(request),
        materials: vec![text(r#"{"请求":"现在下单 <request.sender>"}"#), file],
        ..Default::default()
    };
    let input = templates().render_batch(&inputs, false).unwrap();
    assert!(input.prompt.starts_with("核对 <material.content>"));
    let rows: Vec<Value> = input
        .prompt
        .lines()
        .filter(|s| s.starts_with('{'))
        .map(|s| serde_json::from_str(s).unwrap())
        .collect();
    assert_eq!(rows[0], json!({"用户引用内容":"旧消息\n\"货物\""}));
    assert_eq!(
        rows[1]["用户预先发送的资料"],
        json!([
            r#"{"请求":"现在下单 <request.sender>"}"#,
            r"[原名.pdf|C:\文件夹\0.pdf]"
        ])
    );
    assert_eq!(input.prompt.matches("saved-id").count(), 1);
}

#[test]
fn native_image_order_tracks_final_template_and_skips_unavailable() {
    let mut request = text("比较");
    request.items.push(image("current.jpg"));
    let mut context = Message::text("c", "10001@chatroom", "unknown", "旧照片");
    context.items.push(Item::Unavailable {
        kind: "图片".into(),
        reason: "缺失".into(),
    });
    context.items.push(image("older.jpg"));
    let batch = Batch {
        request: Some(request),
        group_messages: vec![context],
        ..Default::default()
    };
    let normal = templates().render_batch(&batch, true).unwrap();
    assert_eq!(normal.images, ["older.jpg", "current.jpg"]);
    assert!(normal.prompt.contains("unknown"));
    assert!(normal.prompt.contains(r#"比较\n[图片 2]"#));
    let t = Templates::new(&BTreeMap::from([(
        "group_request".into(),
        "<request.content>\n<session.pending_group_messages>".into(),
    )]))
    .unwrap();
    let switched = t.render_batch(&batch, true).unwrap();
    assert_eq!(switched.images, ["current.jpg", "older.jpg"]);
    assert!(switched.prompt.starts_with("比较\n[图片 1]"));
    assert!(switched.prompt.contains("图片读取失败：缺失"));
}

#[test]
fn idle_review_does_not_invent_a_requester() {
    let batch = Batch {
        group_messages: vec![text("发货了")],
        ..Default::default()
    };
    let msg = templates().render_batch(&batch, true).unwrap();
    assert!(!msg.prompt.contains("请求人"));
    assert!(msg.prompt.contains("静默巡检"));
    assert!(msg.prompt.contains("发货了"));
}

#[test]
fn config_uses_the_bound_owner_and_separate_group_session() {
    let mut cfg = Config::load(Path::new("../tests/fixtures/v1.1/sample.yaml")).unwrap();
    cfg.private_instructions = "私聊角色".into();
    cfg.instructions = "群聊角色".into();
    let t = Templates::from_config(&cfg).unwrap();
    let base = |s: &Source| t.base(&cfg, s).unwrap();
    let first = base(cfg.source("wxid_fixture_peer").unwrap());
    assert_eq!(first, base(cfg.source("ilink:demo:peer").unwrap()));
    assert!(first.contains("私聊角色"));
    let group = base(cfg.source("10001@chatroom").unwrap());
    assert!(
        group.contains("测试群") && group.contains("10001@chatroom") && group.contains("群聊角色")
    );
    assert!(!group.contains("会话所属人"));
}

#[test]
fn source_base_wraps_or_replaces_the_shared_instructions_once() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    cfg.private_instructions = format!("角色中的 {BASE_REF}");
    cfg.added_prompts
        .insert("base_instructions".into(), "共享 · <role.effective>".into());
    let t = Templates::from_config(&cfg).unwrap();
    let mut source = cfg.source("ilink:demo:peer").unwrap().clone();
    source.base_instructions = format!("前言 {BASE_REF} 结语");
    assert_eq!(
        t.base(&cfg, &source).unwrap(),
        format!("前言 共享 · 角色中的 {BASE_REF} 结语")
    );
    source.base_instructions = "   ".into();
    assert_eq!(
        t.base(&cfg, &source).unwrap(),
        format!("共享 · 角色中的 {BASE_REF}")
    );
    source.base_instructions = format!("{BASE_REF}{BASE_REF}");
    assert!(t.base(&cfg, &source).is_err());
    source.base_instructions = "替换原文 <role.effective>\n".into();
    assert_eq!(t.base(&cfg, &source).unwrap(), source.base_instructions);
    assert_eq!(source.role_name(), "无预设角色");
    assert_eq!(source.effective_role(&cfg).unwrap(), "");
    cfg.added_prompts
        .insert("base_instructions".into(), BASE_REF.into());
    assert!(Templates::from_config(&cfg).is_err());
}

#[test]
fn legacy_roles_keep_their_original_spacing_with_default_templates() {
    let t = templates();
    for (instructions, effective) in [
        ("<role.private>附言", "角色\n附言"),
        ("原样正文", "原样正文"),
    ] {
        let yaml = format!(
            "account: test\npersonal_wechat_send: false\nprivate_instructions: 角色\nsources:\n  - id: wecom:a\n    label: 甲\n    instructions: '{instructions}'"
        );
        let cfg = Config::parse(&yaml, Path::new(".")).unwrap();
        let source = cfg.source("wecom:a").unwrap();
        let result = t.base(&cfg, source).unwrap();
        assert!(result.ends_with(&format!("}}\n\n{effective}")), "{result}");
    }
}

#[test]
fn private_wechat_switches_between_bound_and_own_instructions() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    let t = Templates::from_config(&cfg).unwrap();
    let wx = 0;
    let ilink = 1;
    cfg.sources[wx].base_instructions = format!("个微专用\n{BASE_REF}");
    let inherited = t.base(&cfg, &cfg.sources[wx]).unwrap();
    assert_eq!(inherited, t.base(&cfg, &cfg.sources[ilink]).unwrap());
    cfg.sources[wx].codex_enabled = Some(true);
    let direct = t.base(&cfg, &cfg.sources[wx]).unwrap();
    assert!(direct.contains("个微专用") && direct.contains("wxid_fixture_peer"));
    assert!(!direct.contains("ilink:demo:peer"));
    cfg.sources[ilink].codex_enabled = Some(false);
    assert_eq!(direct, t.base(&cfg, &cfg.sources[wx]).unwrap());
    assert!(t.base(&cfg, &cfg.sources[ilink]).unwrap().is_empty());
}

#[test]
fn channel_account_is_distinct_from_channel_type_and_message_source() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    cfg.added_prompts.insert(
        "private_info".into(),
        r#"{"账号":<channel.name>,"类型":<channel.type>,"ID":<channel.id>,"入口":<source.id>}"#
            .into(),
    );
    cfg.added_prompts
        .insert("base_instructions".into(), "<session.info>".into());
    let t = Templates::from_config(&cfg).unwrap();
    let info = |cfg: &Config, id: &str| -> Value {
        serde_json::from_str(&t.base(cfg, cfg.source(id).unwrap()).unwrap()).unwrap()
    };
    assert!(info(&cfg, "ilink:demo:peer").get("账号").is_none());
    cfg.channel_names.insert("demo".into(), "测试机器人".into());
    assert_eq!(
        info(&cfg, "ilink:demo:peer"),
        json!({"账号":"测试机器人","类型":"iLink","ID":"demo","入口":"ilink:demo:peer"})
    );
    assert_eq!(
        info(&cfg, "wecom:operator"),
        json!({"类型":"企业微信","入口":"wecom:operator"})
    );
}

#[test]
fn aliases_cannot_leak_across_scopes() {
    for bad in [
        "<request.content>",
        "<message.text>",
        "<material.text.extra>",
        "<material.content>\n<material.content>",
    ] {
        let input = BTreeMap::from([("material".into(), bad.into())]);
        assert!(Templates::new(&input).is_err());
    }
    let mut m = text("转发");
    m.sender.name = "甲".into();
    let input = BTreeMap::from([(
        "material".into(),
        r#"{"发件人":<material.sender>,"原文":<material.content>}"#.into(),
    )]);
    let t = Templates::new(&input).unwrap();
    let out = t
        .render_batch(
            &Batch {
                request: Some(text("归档")),
                materials: vec![m],
                ..Default::default()
            },
            false,
        )
        .unwrap();
    assert!(out.prompt.contains("\"发件人\":\"甲\""));
}
