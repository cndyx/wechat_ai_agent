use bridge::config::{BASE_REF, BRIEFING, Config, SourceKind};
use bridge::routing::resolve;
use bridge::state::{State, references};
use std::path::Path;

fn sample() -> Config {
    Config::load("../tests/fixtures/v1.1/sample.yaml").unwrap()
}

const YAML: &str = r#"
personal_wechat_send: false
account: fixture
working_directory: .
state_dir: example-state
prefer_group_sender: true
group_prefix: /bot
group_reply_to: wecom:group:ops
aibot:
  bot_id_env: EXAMPLE_BOT_ID
  secret_env: EXAMPLE_BOT_SECRET
sources:
  - conversation: wxid_a
    label: 甲
    materials_to: ilink:b:peer
  - conversation: wxid_b
    label: 乙
  - conversation: ilink:a:peer
    ilink_account: a
    label: 丙 iLink
    instructions: "<role.general>\n附加内容"
  - conversation: ilink:b:peer
    ilink_account: b
    label: 甲 iLink
  - conversation: wecom:group:ops
    label: 企业微信群
  - conversation: '100@chatroom'
    label: 个人微信群
  - conversation: '200@chatroom'
    label: 有指定出口
    reply_to: ilink:a:peer
daily_briefing:
  recipients: [ilink:b:peer, ilink:a:peer]
  additional_histories: [other/messages.jsonl]
added_prompts:
  welcome: ""
  attachments: '[<file.display_name>|<file.path>]'
  ilink_request: |-
    <request.content>
    <session.pending_materials>
"#;

fn parse(text: &str) -> anyhow::Result<Config> {
    Config::parse(text, Path::new("offline"))
}

#[test]
fn current_wecom_config_needs_no_management_group() {
    let cfg = parse(YAML).unwrap();
    let group = resolve(&cfg, "wecom:group:ops", "operator", true).unwrap();
    assert_eq!(group.source_id, "wecom:group:ops");
    assert_eq!(group.reply_to, group.source_id);
}

#[test]
fn v11_fixture_without_credentials_keeps_existing_bindings_and_progress() {
    let cfg = sample();
    assert_eq!(cfg.sources.len(), 4);
    assert_eq!(cfg.backend, "codex");
    let state = State::load(&cfg).unwrap();
    let r = resolve(&cfg, "wxid_fixture_peer", "", false).unwrap();
    assert_eq!(r.source_id, "ilink:demo:peer");
    assert_eq!(r.reply_to, "");
    assert_eq!(state.bindings.len(), 1);
    assert_eq!(state.bindings[&r.source_id], "thread-demo");
    assert_eq!(state.cursors["demo"], "page-7");
    assert_eq!(state.bot_ids["demo"], "demo-bot");
    assert_eq!(
        references(&cfg, "demo").unwrap().as_object().unwrap().len(),
        1
    );
    assert!(references(&cfg, "unknown").is_err());
    assert_eq!(
        resolve(&cfg, "10001@chatroom", "", true).unwrap().reply_to,
        "wecom:fixture_ops"
    );
    let wecom = resolve(&cfg, "wecom:peer", "", true).unwrap();
    assert_eq!(wecom.source_id, wecom.reply_to);
    assert_eq!(wecom.kind, SourceKind::WeComPrivate);
}

#[test]
fn backend_change_resets_effective_bindings_but_retains_channel_state() {
    let mut cfg = sample();
    cfg.sources[1].native_id = Some("pinned".into());
    assert_eq!(
        State::load(&cfg).unwrap().bindings["ilink:demo:peer"],
        "pinned"
    );
    cfg.backend = "opencode".into();
    let state = State::load(&cfg).unwrap();
    assert!(state.bindings.is_empty());
    assert_eq!(state.cursors["demo"], "page-7");
    cfg.account = "elsewhere".into();
    assert!(State::load(&cfg).is_err());
    assert_eq!(
        State::load(&sample()).unwrap().bindings["ilink:demo:peer"],
        "thread-demo"
    );
}

#[test]
fn same_peer_different_accounts_keep_separate_bindings_and_cursors() -> anyhow::Result<()> {
    use std::fs;
    let temp = tempfile::tempdir()?;
    let cfg = Config::parse(YAML, temp.path())?;
    let state_dir = &cfg.state_dir;
    for account in ["a", "b"] {
        let dir = state_dir.join("ilink/accounts").join(account);
        fs::create_dir_all(&dir)?;
        let cursor = serde_json::json!({"bot_id":format!("bot-{account}"),"cursor":format!("page-{account}")});
        fs::write(dir.join("cursor.json"), cursor.to_string())?;
        fs::write(
            dir.join("references.json"),
            serde_json::json!({"peer":{"text":account}}).to_string(),
        )?;
    }
    fs::write(
        state_dir.join("sessions.json"),
        r#"{
        "account":"fixture",
        "sessions":{"ilink:a:peer":"thread-a","ilink:b:peer":"thread-b","wxid_a":"obsolete"}
    }"#,
    )?;
    fs::create_dir_all(state_dir.join("briefings"))?;
    fs::write(
        state_dir.join("briefings/state.json"),
        r#"{"session_id":"report"}"#,
    )?;
    let state = State::load(&cfg)?;
    assert_eq!(state.bindings[BRIEFING], "report");
    assert_eq!(state.bindings.len(), 3);
    assert_eq!(
        state.bindings[&resolve(&cfg, "wxid_a", "", false)?.source_id],
        "thread-b"
    );
    for account in ["a", "b"] {
        assert_eq!(state.cursors[account], format!("page-{account}"));
        assert_eq!(state.bot_ids[account], format!("bot-{account}"));
        assert_eq!(references(&cfg, account)?["peer"]["text"], account);
    }
    Ok(())
}

#[test]
fn private_wechat_and_ilink_can_own_independent_conversations() {
    let mut cfg = parse(YAML).unwrap();
    let wx = "wxid_a";
    let link = "ilink:b:peer";
    assert!(!cfg.source(wx).unwrap().uses_codex());
    assert!(cfg.source(link).unwrap().uses_codex());
    assert_eq!(resolve(&cfg, wx, wx, true).unwrap().source_id, link);
    cfg.sources[0].codex_enabled = Some(true);
    cfg.sources[3].codex_enabled = Some(false);
    let direct = resolve(&cfg, wx, wx, true).unwrap();
    assert_eq!(direct.source_id, wx);
    assert_eq!(direct.reply_to, link);
    assert!(resolve(&cfg, link, "", true).unwrap().source_id.is_empty());
    assert_eq!(
        resolve(&cfg, "100@chatroom", wx, true).unwrap().reply_to,
        link
    );
    cfg.sources[0].codex_enabled = Some(false);
    assert!(resolve(&cfg, wx, wx, true).unwrap().source_id.is_empty());
}

#[test]
fn merge_setting_pauses_until_both_source_and_target_allow_it() {
    let mut cfg =
        parse(&YAML.replace("materials_to:", "merge_enabled: false\n    materials_to:")).unwrap();
    let wx = "wxid_a";
    let inbox = "ilink:b:peer";
    assert!(!cfg.source(wx).unwrap().merges_materials());
    assert!(resolve(&cfg, wx, wx, true).unwrap().source_id.is_empty());
    assert_eq!(
        resolve(&cfg, "100@chatroom", wx, true).unwrap().reply_to,
        inbox
    );
    cfg.sources[0].merge_enabled = Some(true);
    assert_eq!(resolve(&cfg, wx, wx, true).unwrap().source_id, inbox);
    cfg.sources[0].codex_enabled = Some(true);
    assert!(!cfg.source(wx).unwrap().merges_materials());
    assert_eq!(resolve(&cfg, wx, wx, true).unwrap().source_id, wx);
    cfg.sources[0].codex_enabled = Some(false);
    assert_eq!(resolve(&cfg, wx, wx, true).unwrap().source_id, inbox);
    cfg.sources[0].materials_to.clear();
    assert!(!cfg.source(wx).unwrap().merges_materials());
    assert!(resolve(&cfg, wx, wx, true).unwrap().source_id.is_empty());
}

#[test]
fn person_default_is_independent_of_material_inbox_and_private_reply_override() {
    use bridge::delivery::plan;
    const WX: &str = "wxid_a";
    const A: &str = "ilink:a:peer";
    const B: &str = "ilink:b:peer";
    let shared = YAML
        .replace("ilink_account:", "person_id: alice\n    ilink_account:")
        .replace("label: 甲 iLink", "label: 备用 iLink")
        .replace("label: 甲\n", "label: 甲\n    person_id: alice\n");
    for (settings, expected) in [
        ("materials_to: ilink:b:peer", A),
        ("materials_to: ilink:a:peer", A),
        ("", A),
        ("reply_to: ilink:b:peer", B),
        ("materials_to: ilink:a:peer\n    reply_to: ilink:b:peer", B),
    ] {
        let mut cfg = parse(&shared.replace("materials_to: ilink:b:peer", settings)).unwrap();
        let inbox = cfg.source(WX).unwrap().materials_to.clone();
        let route = resolve(&cfg, WX, WX, true).unwrap();
        assert_eq!(route.source_id, inbox);
        assert!(route.reply_to.is_empty());
        cfg.sources[0].codex_enabled = Some(true);
        let direct = resolve(&cfg, WX, WX, true).unwrap();
        assert_eq!(direct.source_id, WX);
        assert_eq!(direct.reply_to, expected);
        assert_eq!(resolve(&cfg, "100@chatroom", WX, true).unwrap().reply_to, A);
        let copy = plan(&cfg, B, "session", "[[CC:甲]]内容[[/CC]]");
        assert_eq!(copy.deliveries[0].target, A);
        assert_eq!(cfg.source(WX).unwrap().materials_to, inbox);
    }
    let partial = parse(&shared.replace("label: 甲\n    person_id: alice", "label: 甲")).unwrap();
    assert_eq!(
        partial
            .personal_reply_to(partial.source(WX).unwrap())
            .unwrap()
            .id,
        A
    );
}

#[test]
fn old_personal_reply_field_is_an_inbox_and_legacy_identity() {
    let old = YAML.replace("materials_to:", "reply_to:");
    let mut cfg = parse(&old).unwrap();
    let source = cfg.source("wxid_a").unwrap();
    assert_eq!(source.materials_to, "ilink:b:peer");
    assert!(source.reply_to.is_empty());
    cfg.sources[0].codex_enabled = Some(true);
    assert_eq!(
        resolve(&cfg, "wxid_a", "wxid_a", true).unwrap().reply_to,
        "ilink:b:peer"
    );
}

#[test]
fn private_outlet_must_belong_to_the_same_person_even_when_only_forwarding() {
    let same = YAML.replace("label: 甲", "person_id: alice\n    label: 甲");
    assert!(parse(&same).is_ok());
    let other = same.replacen("person_id: alice", "person_id: bob", 1);
    assert!(parse(&other).is_err());
    assert!(parse(&other.replace("materials_to:", "reply_to:")).is_err());
    assert!(parse(&other.replace("label: 甲\n", "label: 甲\n    codex_enabled: true\n")).is_err());
}

#[test]
fn group_reply_uses_exact_bound_account_without_changing_owner() {
    let config = parse(YAML).unwrap();
    let id = "100@chatroom";
    assert_eq!(config.source(id).unwrap().prefix, "/bot");
    let main = resolve(&config, id, "wxid_a", true).unwrap();
    assert_eq!(main.source_id, id);
    assert_eq!(main.reply_to, "ilink:b:peer");
    assert_eq!(
        resolve(&config, id, "wxid_a", false).unwrap().reply_to,
        "wecom:group:ops"
    );
    assert_eq!(
        resolve(&config, id, "wxid_b", true).unwrap().reply_to,
        "wecom:group:ops"
    );
    assert_eq!(
        resolve(&config, "200@chatroom", "wxid_b", true)
            .unwrap()
            .reply_to,
        "ilink:a:peer"
    );
    assert_eq!(
        resolve(&config, "wecom:group:ops", "wxid_a", true)
            .unwrap()
            .reply_to,
        "wecom:group:ops"
    );
    assert_eq!(
        resolve(&config, "wxid_b", "wxid_b", false)
            .unwrap()
            .source_id,
        ""
    );
    assert!(resolve(&config, "other", "", false).is_err());
}

#[test]
fn daily_has_its_own_session_and_no_direct_reply() {
    let cfg = parse(YAML).unwrap();
    assert_eq!(cfg.sources.last().unwrap().id, BRIEFING);
    let route = resolve(&cfg, BRIEFING, "", false).unwrap();
    assert_eq!(route.kind, SourceKind::Briefing);
    assert_eq!(route.source_id, BRIEFING);
    assert_eq!(route.reply_to, "");
    assert_eq!(
        cfg.daily_briefing.recipients,
        ["ilink:b:peer", "ilink:a:peer"]
    );
    assert_eq!(
        cfg.daily_briefing.additional_histories[0],
        Path::new("offline/other/messages.jsonl")
    );
    assert_eq!(cfg.state_dir, Path::new("offline/example-state"));
}

#[test]
fn draft_roles_apply_only_to_the_preview() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("draft.yaml");
    std::fs::write(
        &path,
        "role.private: 私聊\nrole.group: 群聊\nrole.general: 通用\n",
    )
    .unwrap();
    let cfg = Config::load_with_templates("tests/fixtures/demo.yaml", Some(&path)).unwrap();
    assert_eq!(
        cfg.source("ilink:demo:peer")
            .unwrap()
            .effective_role(&cfg)
            .unwrap(),
        "私聊"
    );
    assert_eq!(
        cfg.source("10001@chatroom")
            .unwrap()
            .effective_role(&cfg)
            .unwrap(),
        "群聊"
    );
    assert_eq!(cfg.general_instructions, "通用");
    assert!(cfg.added_prompts.is_empty());
    assert_ne!(
        Config::load("tests/fixtures/demo.yaml")
            .unwrap()
            .instructions,
        "群聊"
    );
}

#[test]
fn role_and_template_override_keep_the_original_text() {
    let cfg = parse(YAML).unwrap();
    let source = cfg.source("ilink:a:peer").unwrap();
    assert_eq!(source.role, "general");
    assert_eq!(source.base_instructions, format!("{BASE_REF}\n附加内容"));
    assert_eq!(cfg.added_prompts["welcome"], "");
    assert_eq!(
        cfg.added_prompts["ilink_request"],
        "<request.content>\n<session.pending_materials>"
    );
}

#[test]
fn source_base_migrates_only_if_the_new_key_is_absent() {
    let old = r#"instructions: "<role.general>\n附加内容""#;
    let cases = [
        (
            "instructions: 私有正文",
            "custom",
            format!("{BASE_REF}\n私有正文"),
        ),
        (
            "role: group\n    instructions: 私有正文",
            "group",
            format!("{BASE_REF}\n私有正文"),
        ),
        ("instructions: '<role.private>'", "private", BASE_REF.into()),
        (
            "instructions: 旧正文\n    base_instructions: ''",
            "default",
            BASE_REF.into(),
        ),
        (
            "instructions: '<role.group>'\n    base_instructions: 新正文",
            "default",
            "新正文".into(),
        ),
    ];
    for (body, role, expected) in cases {
        let cfg = parse(&YAML.replace(old, body)).unwrap();
        let source = cfg.source("ilink:a:peer").unwrap();
        assert_eq!(source.role, role);
        assert_eq!(source.base_instructions, expected);
    }
    let bad = format!("base_instructions: '{BASE_REF} + {BASE_REF}'");
    assert!(parse(&YAML.replace(old, &bad)).is_err());
}

#[test]
fn briefing_reads_role_and_base_from_the_scheduled_source() {
    for (field, expected) in [
        (
            "instructions: '<role.general>补充'",
            format!("{BASE_REF}\n补充"),
        ),
        (
            "role: general\n  base_instructions: 本次简报",
            "本次简报".into(),
        ),
    ] {
        let cfg = parse(&YAML.replace("daily_briefing:", &format!("daily_briefing:\n  {field}")))
            .unwrap();
        let source = cfg.source(BRIEFING).unwrap();
        assert_eq!(source.role, "general");
        assert_eq!(source.base_instructions, expected);
    }
}

#[test]
fn reply_target_must_be_writable_and_belong_to_the_contact() {
    let text = YAML
        .replace("ilink_account:", "person_id: alice\n    ilink_account:")
        .replace("label: 甲\n", "label: 甲\n    person_id: alice\n")
        .replace("  - conversation: wecom:group:ops",
            "  - conversation: wecom:alice\n    label: 企微私聊\n    person_id: alice\n  - conversation: wecom:group:ops");
    let set = |target: &str| {
        text.replace(
            "ilink_account: a",
            &format!("ilink_account: a\n    reply_to: {target}"),
        )
    };
    for target in ["ilink:a:peer", "ilink:b:peer", "wecom:alice"] {
        let cfg = parse(&set(target)).unwrap();
        assert_eq!(cfg.source("ilink:a:peer").unwrap().reply_to, target);
    }
    for target in ["wxid_a", "wecom:group:ops", "ilink:missing:peer"] {
        assert!(parse(&set(target)).is_err());
    }
    let wrong_owner = set("ilink:b:peer")
        .replacen(
            "person_id: alice\n    ilink_account: b",
            "person_id: bob\n    ilink_account: b",
            1,
        )
        .replace("materials_to: ilink:b:peer", "materials_to: ilink:a:peer");
    assert!(parse(&wrong_owner).is_err());
}

#[test]
fn reject_conflicting_sources_and_unavailable_destinations() {
    for (from, to) in [
        ("wxid_b", "wxid_a"),
        ("ilink_account: b", "ilink_account: a"),
        (
            "materials_to: ilink:b:peer",
            "materials_to: wecom:group:ops",
        ),
        ("reply_to: ilink:a:peer", "reply_to: ilink:missing:peer"),
        (
            "[ilink:b:peer, ilink:a:peer]",
            "[ilink:a:peer, ilink:a:peer]",
        ),
        ("100@chatroom", BRIEFING),
        ("personal_wechat_send: false", "personal_wechat_send: true"),
    ] {
        assert!(parse(&YAML.replace(from, to)).is_err(), "{from} -> {to}");
    }
}
