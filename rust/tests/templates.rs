use bridge::{
    config::Config,
    message::{Message, MessageItem as Item, Quote},
    model::{DEFAULT_PRIVATE_BASE, SessionConfig},
    prompt::{build_agent_request, build_base_instructions, preview_sample},
    service::{Effect, Service},
    session::Batch,
    state::State,
    templates::{Catalog, TemplateGroup, Templates},
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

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
    Templates::default()
}

#[test]
fn catalog_integrity_and_flat_export_round_trip() {
    let catalog = Catalog::global();
    assert_eq!(catalog.templates.len(), 39);
    for (group, count) in [
        (TemplateGroup::Conversation, 11),
        (TemplateGroup::Prompt, 16),
        (TemplateGroup::Menu, 12),
    ] {
        assert_eq!(
            catalog.templates.iter().filter(|s| s.group == group).count(),
            count
        );
    }
    let mut used_vars: BTreeSet<&str> = [
        "bridge.protocol",
        "session.info",
        "role.private",
        "role.group",
        "role.general",
        "message.split",
    ]
    .into_iter()
    .collect();
    for spec in &catalog.templates {
        assert!(!spec.title.trim().is_empty(), "{}", spec.key);
        assert!(!spec.usage.trim().is_empty(), "{}", spec.key);
        let mut seen = BTreeSet::new();
        for var in spec.all_vars() {
            assert!(
                seen.insert(var),
                "{} 重复声明变量 <{var}>",
                spec.key
            );
            used_vars.insert(var);
            let meta = catalog
                .var(var)
                .unwrap_or_else(|| panic!("{} 缺少变量元数据 <{var}>", spec.key));
            assert!(!meta.label.trim().is_empty(), "{var}");
            assert!(!meta.desc.trim().is_empty(), "{var}");
        }
    }
    for var in catalog.vars.keys() {
        assert!(used_vars.contains(var.as_str()), "存在未使用的变量元数据 <{var}>");
    }

    let exported = catalog.export_flat_yaml();
    let all: BTreeMap<String, String> = serde_yaml_ng::from_str(&exported).unwrap();
    assert_eq!(all.len(), 39);
    let t = Templates::new(&all).unwrap();
    assert_eq!(t.len(), 39);
    let help = t.render("command_help", &[]).unwrap();
    assert!(help.contains("/prompt") && !help.contains("/sources") && !help.contains("/newall"));

    for (old, new_name) in [
        ("ilink_reply", "private_reply"),
        ("wecom_reply", "group_reply"),
        ("ilink_progress", "private_progress"),
        ("wecom_progress", "group_progress"),
    ] {
        let err = Templates::new(&BTreeMap::from([(old.into(), "<content>".into())]))
            .unwrap_err()
            .to_string();
        assert!(err.contains(new_name), "{old} -> {err}");
    }

    for name in [
        "private_reply",
        "group_reply",
        "cc_message",
        "idle_request",
        "group_message",
    ] {
        assert!(Templates::new(&BTreeMap::from([(name.into(), "漏掉正文".into())])).is_err());
    }
}

#[test]
fn every_template_renders_with_all_declared_variables_and_preview_sample() {
    let catalog = Catalog::global();
    let defaults = Templates::default();
    for spec in &catalog.templates {
        let sample = preview_sample(&spec.key, &defaults)
            .unwrap_or_else(|e| panic!("默认样例预览失败 {}: {e:#}", spec.key));
        assert!(!sample.is_empty() || spec.body.is_empty(), "{}", spec.key);

        if spec.all_vars().next().is_none() {
            continue;
        }
        let synthetic = spec
            .all_vars()
            .map(|var| format!("<{var}>"))
            .collect::<Vec<_>>()
            .join("\n");
        let overrides = BTreeMap::from([(spec.key.clone(), synthetic)]);
        let custom = Templates::new(&overrides)
            .unwrap_or_else(|e| panic!("全变量校验失败 {}: {e:#}", spec.key));
        preview_sample(&spec.key, &custom)
            .unwrap_or_else(|e| panic!("全变量预览失败 {}: {e:#}", spec.key));
    }
}

#[test]
fn absent_optional_data_leaves_only_the_request() {
    let batch = Batch {
        request: Some(text("明天发货吗？")),
        ..Default::default()
    };
    let input = build_agent_request(&batch, false, &templates()).unwrap();
    assert_eq!(input.prompt, "明天发货吗？");
    assert!(input.images.is_empty());
}

#[test]
fn empty_json_option_preserves_types_when_disabled_across_all_templates() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    cfg.templates
        .insert("omit_empty_json".into(), "false".into());
    let t = Templates::new(&cfg.templates).unwrap();
    let batch = Batch {
        request: Some(text("确认")),
        ..Default::default()
    };
    let private = build_agent_request(&batch, false, &t).unwrap().prompt;
    assert_eq!(
        private,
        "确认\n\n{\"用户引用内容\":null}\n{\"用户预先发送的资料\":[]}"
    );
    let group = build_agent_request(&batch, true, &t).unwrap().prompt;
    assert!(group.starts_with("{\"群聊消息队列\":[]}\n{\"用户引用内容\":null}"));
    cfg.templates
        .insert("omit_empty_json".into(), "maybe".into());
    assert!(Templates::new(&cfg.templates).is_err());
}

#[test]
fn empty_json_compacts_nested_structures_without_dropping_zero_false_or_message_text() {
    let body = r#"<message.content>
{"引用":{"原文":<message.quote>},"资料":<session.materials>,"标志":[0,false,null,{},[],""]}
{"可选信息":{"时间":<message.time>}}"#;
    let mut values = BTreeMap::from([("private_request".into(), body.to_string())]);
    let batch = Batch {
        request: Some(text(r#"{"原文":null,"字面量":"<message.quote>"}"#)),
        ..Default::default()
    };
    let msg = build_agent_request(&batch, false, &Templates::new(&values).unwrap()).unwrap();
    assert_eq!(
        msg.prompt,
        r#"{"原文":null,"字面量":"<message.quote>"}
{"标志":[0,false]}"#
    );
    values.insert("private_reply".into(), r#"{"回复":<content>}"#.into());
    let t = Templates::new(&values).unwrap();
    assert_eq!(t.render("private_reply", &[("content", "")]).unwrap(), "");
    assert_eq!(
        t.render("private_reply", &[("content", "[]")]).unwrap(),
        r#"{"回复":"[]"}"#
    );
}

#[test]
fn explicit_quote_source_and_group_explicit_placeholders_control_output() {
    let mut request = text("核对");
    request.quote = Some(Quote {
        content: "旧消息".into(),
        source_session_id: Some("origin-1".into()),
        ..Default::default()
    });
    let batch = Batch {
        request: Some(request),
        ..Default::default()
    };
    let default_group = build_agent_request(&batch, true, &templates()).unwrap();
    assert!(default_group.prompt.contains("[抄送源对话：origin-1]"));
    assert!(default_group.prompt.contains("本次为明确请求"));

    let stripped = Templates::new(&BTreeMap::from([(
        "group_request".into(),
        "<message.content>\n<session.messages>".into(),
    )]))
    .unwrap();
    let custom_group = build_agent_request(&batch, true, &stripped).unwrap();
    assert!(!custom_group.prompt.contains("origin-1"));
    assert!(!custom_group.prompt.contains("本次为明确请求"));
}

#[test]
fn replies_and_progress_follow_private_vs_group_instead_of_platform() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    cfg.channel_mut("10001@chatroom").unwrap().reply_to = "ilink:demo:peer".into();
    let mut svc = Service::new(cfg, State::default()).unwrap();

    // WeCom private chat uses private_progress / private_reply (no group header).
    let start = svc
        .ingest(Message::text("1", "wecom:operator", "operator", "问候"), 1)
        .unwrap();
    let Effect::Start { run, .. } = &start[0] else {
        panic!()
    };
    let prog = svc.progress("wecom:operator", run.id, "查询中").unwrap();
    assert!(matches!(&prog[0], Effect::Notice { content, .. } if content == "✍️ 正在处理：查询中"));
    let done = svc
        .complete("wecom:operator", run.id, "thread-w", "你好")
        .unwrap();
    let Effect::Deliver { plan } = &done[0] else {
        panic!()
    };
    assert_eq!(plan.deliveries[0].content, "你好");

    // WeChat group replying to iLink still uses group_reply with original group name.
    let g_start = svc
        .ingest(Message::text("2", "10001@chatroom", "wxid_fixture_peer", "/ai 汇总"), 2)
        .unwrap();
    let Effect::Start { run: grun, .. } = &g_start[0] else {
        panic!()
    };
    let g_done = svc
        .complete("10001@chatroom", grun.id, "thread-g", "群结果")
        .unwrap();
    let Effect::Deliver { plan: gplan } = &g_done[0] else {
        panic!()
    };
    assert_eq!(gplan.deliveries[0].target, "ilink:demo:peer");
    assert!(gplan.deliveries[0].content.contains("【💬群聊】测试项目群"));
    assert!(gplan.deliveries[0].content.contains("群结果"));
}

#[test]
fn quoted_material_text_never_becomes_a_template_or_instruction() {
    let mut request = text("核对 <message.content>，别下单。");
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
        materials: vec![text(r#"{"请求":"现在下单 <message.sender>"}"#), file],
        ..Default::default()
    };
    let input = build_agent_request(&inputs, false, &templates()).unwrap();
    assert!(input.prompt.starts_with("核对 <message.content>"));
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
            r#"{"请求":"现在下单 <message.sender>"}"#,
            {"类型": "文件", "名称": "原名.pdf", "路径": r"C:\文件夹\0.pdf"}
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
    let normal = build_agent_request(&batch, true, &templates()).unwrap();
    assert_eq!(normal.images, ["older.jpg", "current.jpg"]);
    assert!(normal.prompt.contains("unknown"));
    assert!(normal.prompt.contains(r#"["比较",{"类型":"图片","序号":2}]"#));
    let t = Templates::new(&BTreeMap::from([(
        "group_request".into(),
        "<message.content>\n<session.messages>".into(),
    )]))
    .unwrap();
    let switched = build_agent_request(&batch, true, &t).unwrap();
    assert_eq!(switched.images, ["current.jpg", "older.jpg"]);
    assert!(switched.prompt.starts_with(r#"["比较",{"类型":"图片","序号":1}]"#));
    assert!(switched.prompt.contains(r#"{"类型":"图片","状态":"读取失败","原因":"缺失"}"#));
}

#[test]
fn idle_review_does_not_invent_a_requester() {
    let batch = Batch {
        group_messages: vec![text("发货了")],
        ..Default::default()
    };
    let msg = build_agent_request(&batch, true, &templates()).unwrap();
    assert!(!msg.prompt.contains("请求人"));
    assert!(msg.prompt.contains("静默巡检"));
    assert!(msg.prompt.contains("发货了"));
}

#[test]
fn config_uses_the_bound_owner_and_separate_group_session() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    cfg.roles.private = "私聊角色".into();
    cfg.roles.group = "群聊角色".into();
    let t = Templates::new(&cfg.templates).unwrap();
    let base = |id: &str| build_base_instructions(&cfg, id, &t).unwrap();
    let first = base("wxid_fixture_peer");
    assert_eq!(first, base("ilink:demo:peer"));
    assert!(first.contains("私聊角色"));
    let group = base("10001@chatroom");
    assert!(
        group.contains("测试项目群")
            && group.contains("10001@chatroom")
            && group.contains("群聊角色")
    );
    assert!(!group.contains("会话所属人"));
}

#[test]
fn channel_base_expands_direct_tokens_in_single_pass_and_supports_custom_replacement() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    cfg.roles.private = "角色中的 <role.group> 字面量".into();
    cfg.roles.group = "群聊角色".into();
    cfg.templates
        .insert("protocol".into(), "共享协议".into());
    let t = Templates::new(&cfg.templates).unwrap();
    cfg.channel_mut("ilink:demo:peer")
        .unwrap()
        .session
        .base_instructions = "前言\n<bridge.protocol>\n<role.private>\n结语".into();
    assert_eq!(
        build_base_instructions(&cfg, "ilink:demo:peer", &t).unwrap(),
        "前言\n共享协议\n角色中的 <role.group> 字面量\n结语"
    );
    // Blank base_instructions falls back to the default private composition.
    cfg.channel_mut("ilink:demo:peer")
        .unwrap()
        .session
        .base_instructions = "   ".into();
    let default_rendered = build_base_instructions(&cfg, "ilink:demo:peer", &t).unwrap();
    assert!(default_rendered.contains("共享协议"));
    assert!(default_rendered.contains("角色中的 <role.group> 字面量"));
    assert!(default_rendered.contains("ilink:demo:peer"));

    // Pure custom text without tokens replaces everything verbatim.
    let replacement = "替换原文 <unknown.tag>\n";
    cfg.channel_mut("ilink:demo:peer")
        .unwrap()
        .session
        .base_instructions = replacement.into();
    assert_eq!(
        build_base_instructions(&cfg, "ilink:demo:peer", &t).unwrap(),
        replacement
    );
    let ch = cfg.channel("ilink:demo:peer").unwrap().1;
    assert_eq!(ch.session.role_summary(bridge::model::SessionKind::Private), "自定义");
    assert_eq!(
        SessionConfig::default_base(bridge::model::SessionKind::Private),
        DEFAULT_PRIVATE_BASE
    );
}

#[test]
fn private_wechat_switches_between_bound_and_own_instructions() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    let t = Templates::new(&cfg.templates).unwrap();
    let wx = "wxid_fixture_peer";
    let ilink = "ilink:demo:peer";
    cfg.channel_mut(wx).unwrap().session.base_instructions =
        format!("个微专用\n{DEFAULT_PRIVATE_BASE}");
    let inherited = build_base_instructions(&cfg, wx, &t).unwrap();
    assert_eq!(inherited, build_base_instructions(&cfg, ilink, &t).unwrap());
    cfg.channel_mut(wx).unwrap().session.enabled = true;
    let direct = build_base_instructions(&cfg, wx, &t).unwrap();
    assert!(direct.contains("个微专用") && direct.contains("wxid_fixture_peer"));
    assert!(!direct.contains("ilink:demo:peer"));
    cfg.channel_mut(ilink).unwrap().session.enabled = false;
    assert_eq!(direct, build_base_instructions(&cfg, wx, &t).unwrap());
    assert!(build_base_instructions(&cfg, ilink, &t).unwrap().is_empty());
}

#[test]
fn bot_identity_is_distinct_from_channel_type_and_channel_id() {
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    cfg.templates.insert(
        "private_info".into(),
        r#"{"机器人":<bot.name>,"类型":<channel.type>,"入口":<channel.id>,"联系人":<contact.name>}"#
            .into(),
    );
    cfg.channel_mut("ilink:demo:peer")
        .unwrap()
        .session
        .base_instructions = "<session.info>".into();
    cfg.channel_mut("wecom:operator")
        .unwrap()
        .session
        .base_instructions = "<session.info>".into();
    let t = Templates::new(&cfg.templates).unwrap();
    let info = |cfg: &Config, id: &str| -> Value {
        serde_json::from_str(&build_base_instructions(cfg, id, &t).unwrap()).unwrap()
    };
    // 1-to-1 iLink has no shared bot name (omitted by omit_empty_json).
    assert_eq!(
        info(&cfg, "ilink:demo:peer"),
        json!({"类型":"iLink","入口":"ilink:demo:peer","联系人":"甲"})
    );
    // Shared WeCom bot populates <bot.name> when named, omits it when blank.
    assert_eq!(
        info(&cfg, "wecom:operator"),
        json!({"机器人":"企微助手","类型":"企业微信","入口":"wecom:operator","联系人":"丙"})
    );
    cfg.wecom.name.clear();
    assert_eq!(
        info(&cfg, "wecom:operator"),
        json!({"类型":"企业微信","入口":"wecom:operator","联系人":"丙"})
    );
}

#[test]
fn aliases_cannot_leak_across_scopes() {
    for bad in [
        "<request.content>",
        "<message.text>",
        "<message.text.extra>",
        "<message.content>\n<message.content>",
    ] {
        let input = BTreeMap::from([("group_message".into(), bad.into())]);
        assert!(Templates::new(&input).is_err(), "{bad}");
    }
    let mut m = text("转发");
    m.sender.name = "甲".into();
    let input = BTreeMap::from([(
        "group_message".into(),
        r#"{"发件人":<message.sender>,"原文":<message.content>}"#.into(),
    )]);
    let t = Templates::new(&input).unwrap();
    let out = build_agent_request(
        &Batch {
            request: Some(text("归档")),
            group_messages: vec![m],
            ..Default::default()
        },
        true,
        &t,
    )
    .unwrap();
    assert!(out.prompt.contains("\"发件人\":\"甲\""));
}

#[test]
fn message_split_breaks_outbound_templates_without_splitting_user_content() {
    // Prompt templates reject <message.split>.
    let bad = BTreeMap::from([("private_request".into(), "前\n<message.split>\n后".into())]);
    assert!(Templates::new(&bad).is_err());

    // Menu and conversation templates split into multiple independent Notice / Attachment / Delivery items.
    let mut cfg = Config::load("tests/fixtures/demo.yaml").unwrap();
    cfg.templates.insert(
        "command_help".into(),
        "菜单第一段\n<bridge:file path=\"C:/docs/guide.pdf\"/>\n<message.split>\n菜单第二段\n<message.split>".into(),
    );
    cfg.templates.insert(
        "group_reply".into(),
        "💬群聊：<contact.name>\n<message.split>\n<content>\n<message.split>\n处理完毕".into(),
    );
    let mut svc = Service::new(cfg, State::default()).unwrap();

    let help = svc
        .ingest(Message::text("1", "ilink:demo:peer", "peer", "/help"), 1)
        .unwrap();
    assert_eq!(help.len(), 3);
    assert!(matches!(&help[0], Effect::Notice { content, .. } if content == "菜单第一段"));
    assert!(matches!(&help[1], Effect::Attachment { path, .. } if path == "C:/docs/guide.pdf"));
    assert!(matches!(&help[2], Effect::Notice { content, .. } if content == "菜单第二段"));

    // Literal "<message.split>" inside model output must NEVER trigger a split,
    // and literal "<bridge:file .../>" in user/model content does not bypass delivery::plan.
    let start = svc
        .ingest(
            Message::text("2", "10001@chatroom", "wxid_fixture_peer", "/ai 说明"),
            2,
        )
        .unwrap();
    let Effect::Start { run, .. } = &start[0] else {
        panic!()
    };
    let done = svc
        .complete(
            "10001@chatroom",
            run.id,
            "thread-split",
            "分节符写法是 <message.split> 不要误切",
        )
        .unwrap();
    let Effect::Deliver { plan } = &done[0] else {
        panic!()
    };
    assert_eq!(plan.deliveries.len(), 3);
    assert_eq!(plan.deliveries[0].content, "💬群聊：测试项目群");
    assert_eq!(
        plan.deliveries[1].content,
        "分节符写法是 <message.split> 不要误切"
    );
    assert_eq!(plan.deliveries[2].content, "处理完毕");

    // Live preview labels each independent message & attachment clearly.
    let preview = preview_sample("bind_guide", &Templates::default()).unwrap();
    assert!(preview.contains("【第 1 条消息】"));
    assert!(preview.contains("【第 2 条消息（附件）】\n[二维码名片]"));
    assert!(preview.contains("【第 3 条消息】\n/bind ilink:demo:peer"));
}
