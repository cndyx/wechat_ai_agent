use bridge::{
    config::Config,
    model::Platform,
    prompt::build_base_instructions,
    state::{State, references},
    templates::Templates,
};
use std::path::Path;

const YAML: &str = r#"
state_dir: state
working_directory: workspace
backend: codex
reasoning_effort: high
roles:
  private: 私聊默认角色
  group: 群聊默认角色
  general: 通用角色

wechat:
  account: wxid_host
  name: 微信小号
  group_prefix: /ai
  group_reply_to: wecom:group:ops
  prefer_group_sender: true

wecom:
  name: 企微助手

contacts:
  - id: person-a
    name: 甲
    kind: person
    channels:
      - id: ilink:a:peer
        platform: ilink
        session:
          base_instructions: |-
            <bridge.protocol>

            <session.info>

            <role.general>
            附加内容
      - id: wxid_a
        platform: wechat
        session: { enabled: false }
        merge_enabled: true
        merge_into: ilink:a:peer
        notifications: false
      - id: wecom:a
        platform: wecom
  - id: person-b
    name: 乙
    kind: person
    channels:
      - id: ilink:b:peer
        platform: ilink
  - id: group-ops
    name: 企业微信群
    kind: group
    channels:
      - id: wecom:group:ops
        platform: wecom
  - id: group-wx
    name: 个人微信群
    kind: group
    channels:
      - id: 100@chatroom
        platform: wechat
        notifications: false
  - id: group-custom
    name: 有指定出口
    kind: group
    channels:
      - id: 200@chatroom
        platform: wechat
        reply_to: ilink:a:peer
        notifications: false

virtual_channels:
  - id: virtual:briefing
    name: 每日简报
    trigger: { kind: daily, time: "21:00" }
    cc_to: ilink:a:peer

templates:
  welcome: ""
  file: '[<file.display_name>|<file.path>]'
  private_request: |-
    <message.content>
    <session.materials>
"#;

fn parse(text: &str) -> anyhow::Result<Config> {
    Config::parse(text, Path::new("offline"))
}

#[test]
fn parses_shared_bots_and_owned_channels_with_routes() {
    let cfg = parse(YAML).unwrap();
    assert_eq!(cfg.ilink_accounts().collect::<Vec<_>>(), ["a", "b"]);
    assert_eq!(cfg.contacts.len(), 5);
    assert_eq!(cfg.all_channels().count(), 7);
    assert_eq!(cfg.wechat.account, "wxid_host");
    assert_eq!(cfg.wecom.name, "企微助手");

    let wx = cfg.route("wxid_a", "wxid_a", false).unwrap();
    assert_eq!(wx.session_id, "ilink:a:peer");
    assert_eq!(wx.reply_to, "");
    assert_eq!(wx.platform, Platform::WeChat);

    let group = cfg.route("wecom:group:ops", "operator", true).unwrap();
    assert_eq!(group.session_id, "wecom:group:ops");
    assert_eq!(group.reply_to, "wecom:group:ops");

    // Explicit group trigger prefers sender's writable outlet when prefer_group_sender=true.
    let by_sender = cfg.route("100@chatroom", "wxid_a", true).unwrap();
    assert_eq!(by_sender.session_id, "100@chatroom");
    assert_eq!(by_sender.reply_to, "ilink:a:peer");

    let idle = cfg.route("100@chatroom", "", false).unwrap();
    assert_eq!(idle.reply_to, "wecom:group:ops");

    let explicit_outlet = cfg.route("200@chatroom", "unknown", true).unwrap();
    assert_eq!(explicit_outlet.reply_to, "ilink:a:peer");
}

#[test]
fn private_cross_channel_reply_works_without_moving_session() {
    let mut cfg = parse(YAML).unwrap();
    cfg.channel_mut("ilink:a:peer").unwrap().reply_to = "wecom:a".into();
    cfg.prepare_and_validate().unwrap();
    let route = cfg.route("ilink:a:peer", "peer", true).unwrap();
    assert_eq!(route.session_id, "ilink:a:peer");
    assert_eq!(route.reply_to, "wecom:a");
}

#[test]
fn private_wechat_can_own_independent_session_and_choose_reply_outlet() {
    let mut cfg = parse(YAML).unwrap();
    let wx = cfg.channel_mut("wxid_a").unwrap();
    wx.session.enabled = true;
    wx.reply_to = "wecom:a".into();
    cfg.prepare_and_validate().unwrap();
    let route = cfg.route("wxid_a", "wxid_a", true).unwrap();
    assert_eq!(route.session_id, "wxid_a");
    assert_eq!(route.reply_to, "wecom:a");

    // Clearing explicit reply_to falls back to the contact's default writable channel (iLink).
    cfg.channel_mut("wxid_a").unwrap().reply_to.clear();
    let fallback = cfg.route("wxid_a", "wxid_a", true).unwrap();
    assert_eq!(fallback.session_id, "wxid_a");
    assert_eq!(fallback.reply_to, "ilink:a:peer");
}

#[test]
fn merge_pauses_when_disabled_or_when_target_session_disabled() {
    let mut cfg = parse(YAML).unwrap();
    cfg.channel_mut("wxid_a").unwrap().merge_enabled = false;
    assert_eq!(cfg.route("wxid_a", "wxid_a", false).unwrap().session_id, "");

    cfg.channel_mut("wxid_a").unwrap().merge_enabled = true;
    cfg.channel_mut("ilink:a:peer").unwrap().session.enabled = false;
    assert_eq!(cfg.route("wxid_a", "wxid_a", false).unwrap().session_id, "");
}

#[test]
fn role_and_template_override_keep_the_original_text() {
    let cfg = parse(YAML).unwrap();
    let (_, ch) = cfg.channel("ilink:a:peer").unwrap();
    assert_eq!(cfg.reasoning_effort, "high");
    assert_eq!(
        ch.session.base_instructions,
        "<bridge.protocol>\n\n<session.info>\n\n<role.general>\n附加内容"
    );
    assert_eq!(cfg.templates["welcome"], "");
    assert_eq!(
        cfg.templates["private_request"],
        "<message.content>\n<session.materials>"
    );
}

#[test]
fn rejects_unknown_fields_and_legacy_v1_yaml() {
    for bad in [
        "account: wxid_old\nsources:\n  - {id: wxid_a, label: 甲}\n",
        "personal_wechat_send: false\n",
        "added_prompts:\n  welcome: hi\n",
        "private_instructions: old\n",
        "bots:\n  a: { platform: ilink }\n",
        "wechat:\n  account: wxid_host\n  extra_field: true\n",
        "reasoning_effort: turbo\n",
    ] {
        assert!(parse(bad).is_err(), "should reject legacy/unknown YAML: {bad}");
    }
}

#[test]
fn rejects_invalid_bots_cross_contact_routes_and_duplicates() {
    // Missing wechat.account when wechat channels exist
    let mut cfg = parse(YAML).unwrap();
    cfg.wechat.account.clear();
    assert!(cfg.prepare_and_validate().is_err());

    // Duplicate iLink account across two channels (iLink is strictly 1-to-1)
    let mut cfg = parse(YAML).unwrap();
    cfg.contacts[1].channels[0].id = "ilink:a:other-peer".into();
    assert!(cfg.prepare_and_validate().is_err());

    // Cross-contact merge_into
    let mut cfg = parse(YAML).unwrap();
    cfg.channel_mut("wxid_a").unwrap().merge_into = "ilink:b:peer".into();
    assert!(cfg.prepare_and_validate().is_err());

    // Cross-contact private reply_to
    let mut cfg = parse(YAML).unwrap();
    cfg.channel_mut("ilink:a:peer").unwrap().reply_to = "ilink:b:peer".into();
    assert!(cfg.prepare_and_validate().is_err());

    // Read-only reply target
    let mut cfg = parse(YAML).unwrap();
    cfg.channel_mut("ilink:a:peer").unwrap().reply_to = "wxid_a".into();
    assert!(cfg.prepare_and_validate().is_err());

    // Read-only virtual channel CC target
    let mut cfg = parse(YAML).unwrap();
    cfg.virtual_channel_mut(bridge::model::VIRTUAL_BRIEFING)
        .unwrap()
        .cc_to = "wxid_a".into();
    assert!(cfg.prepare_and_validate().is_err());

    // Invalid daily schedule format
    let mut cfg = parse(YAML).unwrap();
    cfg.virtual_channel_mut(bridge::model::VIRTUAL_BRIEFING)
        .unwrap()
        .trigger = bridge::model::TriggerConfig::Daily {
        time: "25:99".into(),
    };
    assert!(cfg.prepare_and_validate().is_err());
}

#[test]
fn backend_change_resets_effective_bindings_but_retains_channel_state() {
    let dir = tempfile::tempdir().unwrap();
    let state_dir = dir.path().join("state");
    std::fs::create_dir_all(state_dir.join("ilink/accounts/a")).unwrap();
    std::fs::write(
        state_dir.join("sessions.json"),
        r#"{"account":"wxid_host","backend":"codex","sessions":{"ilink:a:peer":"t-1"}}"#,
    )
    .unwrap();
    std::fs::write(
        state_dir.join("ilink/accounts/a/cursor.json"),
        r#"{"bot_id":"bot-a","cursor":"c-7"}"#,
    )
    .unwrap();
    let mut cfg = Config::parse(YAML, dir.path()).unwrap();
    let same = State::load(&cfg).unwrap();
    assert_eq!(same.bindings["ilink:a:peer"], "t-1");
    assert_eq!(same.cursors["a"], "c-7");
    assert_eq!(same.bot_ids["a"], "bot-a");
    assert!(references(&cfg, "a").unwrap().is_object());
    assert!(references(&cfg, "unknown").is_err());

    cfg.backend = "opencode".into();
    let switched = State::load(&cfg).unwrap();
    assert!(switched.bindings.is_empty());
    assert_eq!(switched.cursors["a"], "c-7");
}

#[test]
fn draft_roles_and_virtual_channel_base_instructions_work() {
    let cfg = parse(YAML).unwrap();
    let t = Templates::new(&cfg.templates).unwrap();
    let base = build_base_instructions(&cfg, "ilink:a:peer", &t).unwrap();
    assert!(base.contains("通用角色") && base.contains("附加内容"));
    let brief = build_base_instructions(&cfg, bridge::model::VIRTUAL_BRIEFING, &t).unwrap();
    assert!(brief.contains("每日简报"));
    assert!(brief.contains("virtual:briefing"));
    assert!(brief.contains("通用角色"));
    assert!(brief.contains("甲"));
}
