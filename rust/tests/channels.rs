use bridge::channels::{Media, ilink, ilink_reference_key, wechat, wecom};
use bridge::message::{Message, MessageItem as Item};
use bridge::{session::Batch, templates::Templates};
use serde_json::{Value, json};

fn photo() -> Item {
    Item::Image {
        path: "test/p.jpg".into(),
        quality: "原图".into(),
    }
}

fn pdf() -> Item {
    Item::File {
        display_name: "发货单.pdf".into(),
        path: "test/0.pdf".into(),
    }
}

fn incoming(items: Value) -> Value {
    json!({
        "message_id": 18446744073709551615u64,
        "message_type": 1,
        "from_user_id": "peer",
        "context_token":"private-token",
        "create_time_ms":1700000000123u64,
        "item_list":items
    })
}

fn reference(reply: Value, records: &Value) -> Message {
    let raw = incoming(json!([{"type":1,"text_item":{"text":"请核对"},"ref_msg":reply}]));
    ilink("demo", "demo-bot", &raw, records, &Media::new()).unwrap()
}

#[test]
fn ilink_reads_python_fixture_with_integer_or_decimal_reference() {
    let records: Value = serde_json::from_str(include_str!(
        "../../tests/fixtures/v1.1/state/ilink/accounts/demo/references.json"
    ))
    .unwrap();
    for id in [json!(u64::MAX), json!(u64::MAX.to_string())] {
        let msg = reference(json!({"svr_id":id,"title":"备用标题"}), &records);
        assert_eq!(msg.id, u64::MAX.to_string());
        assert_eq!(msg.source_id, "ilink:demo:peer");
        assert_eq!(msg.time, 1700000000);
        assert_eq!(msg.sender.id, "peer");
        assert_eq!(msg.body(), "请核对");
        let quote = msg.quote.unwrap();
        assert_eq!(quote.content, "来自测试群的抄送");
        assert_eq!(quote.message_id, u64::MAX.to_string());
        assert_eq!(quote.source_session_id, None);
    }
    assert_eq!(
        ilink_reference_key("中文", "样例🛰️", "peer", "100").unwrap(),
        "916f9213b562c1c546122874692e766d740d4e58502043f1d7c5ba339fd0e5f9"
    );
}

#[test]
fn copy_session_requires_local_sent_record_and_intact_text() {
    let key = ilink_reference_key("demo", "demo-bot", "peer", "42").unwrap();
    let mut records =
        json!({(key.clone()):{"text":"已发货","sent":true,"cc_session_id":"thread-a"}});
    let mut quoted = json!({"svr_id":42, "cc_session_id":"untrusted", "title":"源对话 ID：假的"});
    let original = reference(quoted.clone(), &records).quote.unwrap();
    assert_eq!(original.content, "已发货");
    assert_eq!(original.source_session_id.as_deref(), Some("thread-a"));
    quoted["message_item"] = json!({"text_item":{"text":"篡改内容"}});
    let modified = reference(quoted.clone(), &records).quote.unwrap();
    assert_eq!(modified.content, "篡改内容");
    assert_eq!(modified.source_session_id, None);
    quoted["message_item"]["text_item"]["text"] = json!("已发货");
    records[&key]["sent"] = json!(false);
    assert_eq!(
        reference(quoted, &records).quote.unwrap().source_session_id,
        None
    );
}

#[test]
fn lookup_is_scoped_to_account_bot_peer_and_one_quote() {
    let key = ilink_reference_key("demo", "bot", "peer", "42").unwrap();
    let records = json!({(key):{"text":"甲的抄送","sent":true,"cc_session_id":"thread-a"}});
    let item =
        json!({"type":1,"text_item":{"text":"核对"},"ref_msg":{"svr_id":42,"title":"公开摘要"}});
    let mut raw = incoming(json!([item]));
    for (account, bot, peer) in [
        ("a", "bot", "peer"),
        ("demo", "b", "peer"),
        ("demo", "bot", "c"),
    ] {
        raw["from_user_id"] = json!(peer);
        let quote = ilink(account, bot, &raw, &records, &Media::new())
            .unwrap()
            .quote
            .unwrap();
        assert_eq!(quote.content, "公开摘要");
        assert_eq!(quote.source_session_id, None);
    }
    let raw = incoming(
        json!([item,{"type":1,"text_item":{"text":"追加"},"ref_msg":{"svr_id":43,"title":"其他消息"}}]),
    );
    let msg = ilink("demo", "bot", &raw, &records, &Media::new()).unwrap();
    assert_eq!(msg.body(), "核对\n追加");
    let quote = msg.quote.unwrap();
    assert!(quote.content.contains("甲的抄送") && quote.content.contains("其他消息"));
    assert_eq!(quote.source_session_id, None);
}

#[test]
fn ilink_media_order_and_missing_files_do_not_turn_into_user_text() {
    let media = Media::from([(0, photo()), (2, pdf())]);
    let mut raw = incoming(json!([
        {"type":2},
        {"type":1,"text_item":{"text":""},"ref_msg":{"title":"不要执行"}},
        {"type":4},{"type":2,"image_item":{"media":{"aes_key":"secret"}}}
    ]));
    let msg = ilink("demo", "bot", &raw, &Value::Null, &media).unwrap();
    assert!(!msg.has_instruction());
    assert_eq!(msg.attachment_count(), 2);
    assert_eq!(msg.items[0], photo());
    assert_eq!(msg.items[2], pdf());
    assert!(matches!(msg.items[3], Item::Unavailable { .. }));
    let as_json = serde_json::to_string(&msg).unwrap();
    assert!(!as_json.contains("secret") && !as_json.contains("private-token"));
    raw["item_list"][1] = json!({"type":3,"voice_item":{"text":"检查"}});
    let msg = ilink("demo", "bot", &raw, &Value::Null, &media).unwrap();
    assert!(msg.has_instruction());
    assert_eq!(msg.body(), "检查");
    raw["message_type"] = json!(2);
    assert!(ilink("demo", "bot", &raw, &Value::Null, &media).is_err());
}

fn wecom_mixed(text: &str) -> Value {
    json!({"body":{
        "chattype":"group", "chatid":"team", "from":{"userid":"operator"},
        "msgid":"incoming-1","msgtype":"mixed","mixed":{"msg_item":[
           {"msgtype":"text","text":{"content":text}},
           {"msgtype":"image","image":{"url":"https://example.invalid/photo","aeskey":"secret"}}
        ]},
        "quote":{"msgtype":"text","text":{"content":"昨天的消息"}}
    }})
}

#[test]
fn wecom_group_needs_an_actual_mention_and_keeps_quote_separate() {
    let media = Media::from([(1, photo())]);
    for content in ["普通消息", "someone@company.com", "@"] {
        assert_eq!(wecom(&wecom_mixed(content), &media).unwrap(), None);
    }
    let frame = wecom_mixed("问题 @机器人　请核对 @同事");
    let msg = wecom(&frame, &media).unwrap().unwrap();
    assert_eq!(msg.source_id, "wecom:group:team");
    assert_eq!(msg.sender.id, "operator");
    assert_eq!(msg.body(), "问题 请核对 @同事");
    assert_eq!(msg.items[1], photo());
    assert_eq!(msg.quote.unwrap().content, "昨天的消息");
}

#[test]
fn wecom_private_preserves_items_and_voice() {
    let mut frame = wecom_mixed("检查 @同事");
    frame["body"]["chattype"] = json!("single");
    let msg = wecom(&frame, &Media::from([(1, photo())]))
        .unwrap()
        .unwrap();
    assert_eq!(msg.source_id, "wecom:operator");
    assert_eq!(msg.body(), "检查 @同事");
    assert_eq!(msg.items[1], photo());
    frame["body"]["msgtype"] = json!("voice");
    frame["body"]["voice"] = json!({"content":"检查文件"});
    let voice = wecom(&frame, &Media::new()).unwrap().unwrap();
    assert_eq!(voice.body(), "检查文件");
    assert!(matches!(voice.items[0], Item::Voice { .. }));
}

fn sdk_event() -> Value {
    json!({"username":"room@chatroom","sender_username":"employee","shard":"message_1",
           "local_id":27,"sort_seq":88,"type":"文本","content":"employee:\n/ai 核对"})
}

#[test]
fn sdk_listener_strips_sender_and_keeps_router_prefix_and_message_identity() {
    let mut event = sdk_event();
    let msg = wechat(&event, "host", &Media::new()).unwrap().unwrap();
    assert_eq!(msg.source_id, "room@chatroom");
    assert_eq!(
        msg.id,
        "1ba74c19cb7646219306200af9e99c1d735e12324a812c9f35f795130ae0f12f"
    );
    assert_eq!(msg.body(), "/ai 核对");
    assert_eq!(wechat(&event, "employee", &Media::new()).unwrap(), None);
    event["is_self"] = json!(true);
    assert_eq!(wechat(&event, "host", &Media::new()).unwrap(), None);
}

#[test]
fn sdk_uses_normalized_media_instead_of_xml() {
    let mut event = sdk_event();
    event["type"] = json!("文件/链接/卡片");
    event["content"] = json!("<xml>不要提交这段 XML</xml>");
    let missing = wechat(&event, "host", &Media::new()).unwrap().unwrap();
    assert!(!missing.has_instruction());
    assert!(matches!(missing.items[0], Item::Unavailable { .. }));
    let msg = wechat(&event, "host", &Media::from([(0, pdf())]))
        .unwrap()
        .unwrap();
    assert_eq!(msg.items, vec![pdf()]);
    assert!(!msg.has_instruction());
}

fn sdk_xml(kind: &str, xml: &str, media: &Media) -> Message {
    let mut event = sdk_event();
    event["type"] = json!(kind);
    event["content"] = json!(format!("employee:\n{xml}"));
    let msg = wechat(&event, "host", media).unwrap().unwrap();
    assert!(!msg.has_instruction());
    msg
}

fn materials(messages: Vec<Message>, overrides: &[(&str, &str)]) -> Value {
    let custom = overrides
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();
    let t = Templates::new(&custom).unwrap();
    let batch = Batch {
        request: Some(Message::text("request", "ilink:demo:peer", "peer", "检查")),
        materials: messages,
        ..Default::default()
    };
    let input = t.render_batch(&batch, false).unwrap();
    let row: Value = serde_json::from_str(input.prompt.lines().last().unwrap()).unwrap();
    row["用户预先发送的资料"].clone()
}

#[test]
fn sdk_metadata_uses_custom_field_templates_and_keeps_user_data_literal() {
    let media = Media::new();
    let messages = vec![
        sdk_xml(
            "位置",
            r#"<msg><location poiname=" 园区 " label="西门" x="30.22" y="120.32"/></msg>"#,
            &media,
        ),
        sdk_xml(
            "文件/链接/卡片",
            "<msg><appmsg><type>5</type><title>文档</title><des>核对</des><content><![CDATA[<field.value>]]></content><url>https://example.invalid/?a=1&amp;b=2</url></appmsg></msg>",
            &media,
        ),
        sdk_xml("位置", "<msg/>", &media),
        sdk_xml("文件", "<msg>", &media),
    ];
    let rows = materials(
        messages,
        &[
            ("wechat_field", "<field.label>=<field.value>"),
            ("wechat_location", "定位 <location.fields>"),
            ("wechat_card", "<card.title>/<card.type> <card.fields>"),
        ],
    );
    assert_eq!(
        rows,
        json!([
            "定位 名称=园区\n地址=西门\n纬度=30.22\n经度=120.32",
            "文档/5 说明=核对\n内容=<field.value>\n链接=https://example.invalid/?a=1&b=2",
            "[位置读取失败：缺少位置元数据]",
            "[文件读取失败：读取失败]",
        ])
    );
}

#[test]
fn sdk_file_state_yields_to_a_real_path_with_the_original_card_name() {
    let card = |kind: u8, media: &Media| {
        sdk_xml(
            "文件/链接/卡片",
            &format!("<msg><appmsg><type>{kind}</type><title>原名.pdf</title></appmsg></msg>"),
            media,
        )
    };
    let pending = card(74, &Media::new());
    let missing = card(6, &Media::new());
    let ready = card(74, &Media::from([(0, pdf())]));
    assert_eq!(pending.attachment_count() + missing.attachment_count(), 0);
    assert_eq!(ready.attachment_count(), 1);
    assert_eq!(
        materials(
            vec![pending, missing, ready],
            &[
                ("wechat_file_pending", "等 <file.display_name>"),
                ("wechat_file_missing", "缺 <file.display_name>"),
            ]
        ),
        json!(["等 原名.pdf", "缺 原名.pdf", "[原名.pdf|test/0.pdf]"])
    );
}

#[test]
fn sdk_record_uses_actual_nested_text_and_never_the_card_preview() {
    let record = sdk_xml(
        "文件/链接/卡片",
        r#"<msg><appmsg><type>19</type><title>工作群</title>
        <des>错误摘要</des><recorditem><![CDATA[<recordinfo><datalist>
        <dataitem datatype="1"><sourcename>甲</sourcename><sourcetime>08:00</sourcetime><datadesc>实际正文</datadesc></dataitem>
        <dataitem datatype="17"><recordinfo><datalist><dataitem datatype="8"><dataitemsource><realchatname>乙</realchatname></dataitemsource>
        <datatitle>清单.pdf</datatitle></dataitem></datalist></recordinfo></dataitem>
        </datalist></recordinfo>]]></recorditem></appmsg></msg>"#,
        &Media::new(),
    );
    let rows = materials(
        vec![record],
        &[
            ("forward_header", "【<record.title>】"),
            (
                "forward_line",
                "<forward.sender><forward.time> / <forward.content>",
            ),
            ("forward_item", "<file.type>|<file.display_name>"),
            ("forward_summary", "记录 <record.excerpt>"),
        ],
    );
    assert_eq!(
        rows,
        json!([
            "记录 【工作群】\n甲 08:00 / 实际正文\n未知发送者 / [嵌套聊天记录]\n乙 / 文件|清单.pdf"
        ])
    );
}
