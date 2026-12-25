#![cfg(windows)]

#[path = "common/ilink.rs"]
pub mod ilink_mock;

use anyhow::Result;
#[path = "common/codex.rs"]
mod codex_mock;
use bridge::{
    ilink::{Login, account_id, save_login},
    trial::Trial,
};
use codex_mock::fake_codex;
use ilink_mock::{Call, Reply, inbound, incoming_file, mock, mock_media};
use serde_json::{Value, json};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::mpsc::Receiver,
    time::Duration,
};
use tempfile::tempdir;

fn provision(root: &Path, login: &Login) -> Result<PathBuf> {
    let account = account_id(&login.ilink_bot_id);
    let path = root.join("trial.yaml");
    fs::create_dir(root.join("workspace"))?;
    save_login(&root.join("state/ilink/accounts").join(&account), login)?;
    fs::write(
        &path,
        format!(
            r#"state_dir: state
working_directory: workspace
roles:
  private: trial-role
templates:
  welcome: greet
  usage_ilink: guide
contacts:
  - id: person-test
    name: Test
    kind: person
    channels:
      - id: ilink:{account}:peer-a
        platform: ilink
"#
        ),
    )?;
    Ok(path)
}

fn receive(calls: &Receiver<Call>) -> Call {
    calls.recv_timeout(Duration::from_secs(2)).unwrap()
}

fn sent(calls: &Receiver<Call>, id: u64) -> String {
    let call = receive(calls);
    assert!(call.request.contains("/sendmessage"));
    let msg = &call.body["msg"];
    assert_eq!(msg["to_user_id"], "peer-a");
    assert_eq!(msg["context_token"], format!("context-{id}"));
    msg["item_list"][0]["text_item"]["text"]
        .as_str()
        .unwrap()
        .into()
}

#[test]
fn rejects_shared_state_foreign_login_pinned_thread_and_second_listener() -> Result<()> {
    let dir = tempdir()?;
    let (login, _) = mock(vec![]);
    let path = provision(dir.path(), &login)?;
    let text = fs::read_to_string(&path)?;
    let other = dir.path().join("config.yaml");
    fs::write(&other, &text)?;
    assert!(Trial::open(&other, None).is_err());
    for (key, invalid) in [
        ("state_dir: state", "state_dir: ../state"),
        (
            "working_directory: workspace",
            "working_directory: ../workspace",
        ),
        ("peer-a", "peer-b"),
        (
            "peer-a",
            "peer-a\n        session:\n          native_id: existing",
        ),
        (
            "platform: ilink",
            "platform: ilink\n  - id: person-wecom\n    name: Second\n    kind: person\n    channels:\n      - { id: wecom:someone, platform: wecom }",
        ),
    ] {
        let modified = text.replace(key, invalid);
        fs::write(&path, modified)?;
        assert!(Trial::open(&path, None).is_err(), "{invalid}");
    }
    fs::write(&path, text)?;
    let first = Trial::open(&path, None)?;
    assert!(Trial::open(&path, None).is_err());
    drop(first);
    Trial::open(&path, None)?;
    Ok(())
}

#[test]
fn loopback_waits_for_input_replies_once_and_resumes_then_resets() -> Result<()> {
    let dir = tempdir()?;
    let first = inbound(1, "alpha");
    let (login, calls) = mock(vec![
        (200, json!({"ret":0,"get_updates_buf":"boot","msgs":[]})),
        (
            200,
            json!({"ret":0,"get_updates_buf":"next","msgs":[first,first,inbound(2,"beta")]}),
        ),
        (200, json!({"ret":0,"message_id":101})),
        (200, json!({"ret":0,"message_id":102})),
        (
            200,
            json!({"ret":0,"get_updates_buf":"last","msgs":[inbound(3,"again"),inbound(4,"/new")]}),
        ),
        (200, json!({"ret":0,"message_id":103})),
        (200, json!({"ret":0,"message_id":104})),
    ]);
    let path = provision(dir.path(), &login)?;
    let sessions = dir.path().join("state/sessions.json");
    let account = account_id(&login.ilink_bot_id);
    let native = || -> Result<Value> {
        let state: Value = serde_json::from_slice(&fs::read(&sessions)?)?;
        Ok(state["sessions"][format!("ilink:{account}:peer-a")].clone())
    };
    let codex = fake_codex(
        r#"
        $app = Receive-Rpc thread/start '"result":{"thread":{"id":"A"}}'
        if (!($app.cwd -match 'workspace[\\/][a-f0-9]{16}$') -or !$app.baseInstructions.Contains('trial-role')) { throw 'wrong workspace' }
        $one = Receive-Rpc turn/start '"result":{"turn":{"id":"1"}}'
        if ($one.input[0].text -ne 'alpha') { throw 'bad request' }
        Complete-Turn A 1 first
        Complete-Turn A 1 duplicate
        $two = Receive-Rpc turn/steer '"error":{"code":-32600,"message":"no active turn"}'
        $three = Receive-Rpc turn/start '"result":{"turn":{"id":"2"}}'
        if ($two.input[0].text -ne 'beta' -or $three.input[0].text -ne 'beta') { throw 'lost follow-up' }
        Complete-Turn A 2 second
    "#,
    )?;
    Trial::open(&path, None)?.run(codex, true)?;
    assert_eq!(receive(&calls).body["get_updates_buf"], "");
    assert_eq!(receive(&calls).body["get_updates_buf"], "boot");
    assert_eq!(sent(&calls, 1), "first");
    assert_eq!(sent(&calls, 2), "second");
    assert_eq!(native()?, "A");

    let codex = fake_codex(
        r#"
        $app = Receive-Rpc thread/resume '"result":{"thread":{"id":"A"}}'
        if ($app.threadId -ne 'A') { throw 'missing persisted session' }
        $null = Receive-Rpc turn/start '"result":{"turn":{"id":"3"}}'
        $null = Receive-Rpc turn/interrupt '"result":{}'
        Complete-Turn A 3 stale
        $null = Receive-Rpc thread/archive '"result":{}'
        $null = Receive-Rpc thread/start '"result":{"thread":{"id":"B"}}'
        $new = Receive-Rpc turn/start '"result":{"turn":{"id":"4"}}'
        if ($new.threadId -ne 'B' -or $new.input[0].text -ne 'greet') { throw 'not a fresh greeting' }
        Complete-Turn B 4 hello
    "#,
    )?;
    Trial::open(&path, None)?.run(codex, true)?;
    assert_eq!(receive(&calls).body["get_updates_buf"], "next");
    assert_eq!(sent(&calls, 4), "guide");
    assert_eq!(sent(&calls, 4), "hello");
    assert_eq!(native()?, "B");
    Ok(())
}

#[test]
fn accepted_steer_uses_latest_context_and_media_stays_out_of_codex() -> Result<()> {
    let dir = tempdir()?;
    let mut image = inbound(7, "");
    image["item_list"] = json!([{"type":2}]);
    let (login, calls) = mock(vec![
        (
            200,
            json!({"ret":0,"get_updates_buf":"next","msgs":[inbound(5,"alpha"),inbound(6,"beta"),image]}),
        ),
        (200, json!({"ret":0,"message_id":105})),
        (200, json!({"ret":0,"message_id":106})),
    ]);
    let path = provision(dir.path(), &login)?;
    let codex = fake_codex(
        r#"
        $null = Receive-Rpc thread/start '"result":{"thread":{"id":"A"}}'
        $null = Receive-Rpc turn/start '"result":{"turn":{"id":"1"}}'
        $null = Receive-Rpc turn/steer '"result":{"turnId":"1"}'
        Complete-Turn A 1 combined
    "#,
    )?;
    Trial::open(&path, None)?.run(codex, true)?;
    receive(&calls);
    assert!(sent(&calls, 7).contains("未能读取"));
    assert_eq!(sent(&calls, 6), "combined");
    Ok(())
}

#[test]
fn unconfirmed_steer_and_failed_send_do_not_repeat_or_replace_the_original_reply() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (
            200,
            json!({"ret":0,"get_updates_buf":"next","msgs":[inbound(8,"alpha"),inbound(9,"beta")]}),
        ),
        (200, json!({"ret":-2, "errmsg":"denied"})),
        (200, json!({"ret":0,"message_id":107})),
    ]);
    let path = provision(dir.path(), &login)?;
    let codex = fake_codex(
        r#"
        $null = Receive-Rpc thread/start '"result":{"thread":{"id":"A"}}'
        $null = Receive-Rpc turn/start '"result":{"turn":{"id":"1"}}'
        $null = Receive-Rpc turn/steer '"result":{}'
        Complete-Turn A 1 original
    "#,
    )?;
    let err = Trial::open(&path, None)?.run(codex, true).unwrap_err();
    assert!(err.to_string().contains("未自动重试"));
    receive(&calls);
    assert!(sent(&calls, 9).contains("未确认"));
    assert_eq!(sent(&calls, 8), "original");
    Ok(())
}

#[test]
fn failed_thread_start_reports_failure_without_disclosing_the_rpc_payload() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (
            200,
            json!({"ret":0,"get_updates_buf":"next","msgs":[inbound(10,"alpha")]}),
        ),
        (200, json!({"ret":0,"message_id":108})),
    ]);
    let path = provision(dir.path(), &login)?;
    let codex = fake_codex(
        r#"
        $null = Receive-Rpc thread/start '"error":{"code":400,"message":"fake-private-value"}'
    "#,
    )?;
    let err = Trial::open(&path, None)?.run(codex, true).unwrap_err();
    assert!(!format!("{err:#}").contains("fake-private-value"));
    receive(&calls);
    let notice = sent(&calls, 10);
    assert!(notice.contains("无法启动模型对话") && !notice.contains("fake-private-value"));
    assert!(!dir.path().join("state/sessions.json").exists());
    Ok(())
}

#[test]
fn bind_sends_only_the_bot_card_without_changing_bindings_or_starting_codex() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock_media(|_| {
        vec![
            Reply::Json(200, json!({"msgs":[inbound(9,"/bind")]})),
            Reply::Json(200, json!({"upload_param":"ticket"})),
            Reply::Upload("card-ref"),
            Reply::Json(200, json!({"ret":0})),
        ]
    });
    let path = provision(dir.path(), &login)?;
    let mut cfg = bridge::config::Config::parse_raw(&fs::read_to_string(&path)?)?;
    cfg.contacts[0].channels[0].session.enabled = false;
    cfg.contacts[0].channels[0].notifications = false;
    let config = serde_yaml_ng::to_string(&cfg)?;
    fs::write(&path, &config)?;
    fs::write(dir.path().join("state/wechat-contact-qr.jpg"), b"test-card")?;
    Trial::open(&path, None)?.run(fake_codex("")?, true)?;
    receive(&calls);
    let upload = receive(&calls);
    assert_eq!(upload.body["media_type"], 1);
    assert!(receive(&calls).request.starts_with("POST /c2c/upload"));
    let card = receive(&calls).body;
    assert_eq!(card["msg"]["context_token"], "context-9");
    assert_eq!(card["msg"]["to_user_id"], "peer-a");
    assert_eq!(card["msg"]["item_list"][0]["type"], 2);
    assert_eq!(fs::read_to_string(path)?, config);
    assert!(!dir.path().join("state/sessions.json").exists());
    Ok(())
}

#[test]
fn bind_without_a_card_sends_a_configuration_notice() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (200, json!({"msgs":[inbound(10,"/bind")]})),
        (200, json!({"ret":0})),
    ]);
    let path = provision(dir.path(), &login)?;
    Trial::open(&path, None)?.run(fake_codex("")?, true)?;
    receive(&calls);
    assert!(sent(&calls, 10).contains("未配置"));
    Ok(())
}

#[test]
fn trial_commands_only_describe_available_actions() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (
            200,
            json!({"ret":0,"msgs":[inbound(11,"/status"),inbound(12,"/clear"),inbound(13,"/help")]}),
        ),
        (200, json!({"ret":0,"message_id":109})),
        (200, json!({"ret":0,"message_id":110})),
        (200, json!({"ret":0,"message_id":111})),
    ]);
    let path = provision(dir.path(), &login)?;
    Trial::open(&path, None)?.run(fake_codex("")?, true)?;
    receive(&calls);
    let status = sent(&calls, 11);
    assert!(status.contains("Codex") && !status.contains("/bind"));
    assert_eq!(sent(&calls, 12), "已清空待交资料，保留当前对话。");
    let help = sent(&calls, 13);
    assert!(help.contains("/new") && !help.contains("/bind"));
    assert!(!dir.path().join("state/sessions.json").exists());
    Ok(())
}

#[test]
fn continuous_listener_uses_the_committed_cursor_and_stops_on_rejection() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (
            200,
            json!({"ret":0,"get_updates_buf":"first","msgs":[inbound(14,"/status")]}),
        ),
        (200, json!({"ret":0,"message_id":112})),
        (
            200,
            json!({"ret":0,"get_updates_buf":"second","msgs":[inbound(14,"/status"),inbound(15,"/help")]}),
        ),
        (200, json!({"ret":0,"message_id":113})),
        (200, json!({"ret":-14})),
    ]);
    let path = provision(dir.path(), &login)?;
    let err = Trial::open(&path, None)?
        .run(fake_codex("")?, false)
        .unwrap_err();
    assert!(err.to_string().contains("getupdates"));
    assert_eq!(receive(&calls).body["get_updates_buf"], "");
    assert!(sent(&calls, 14).contains("Codex"));
    assert_eq!(receive(&calls).body["get_updates_buf"], "first");
    assert!(sent(&calls, 15).contains("/new"));
    assert_eq!(receive(&calls).body["get_updates_buf"], "second");
    Trial::open(&path, None)?;
    Ok(())
}

#[test]
fn staged_file_and_photo_reach_one_voice_turn_and_return_to_its_context() -> Result<()> {
    use base64::{Engine, engine::general_purpose::STANDARD};
    let dir = tempdir()?;
    let pdf = b"%PDF-1.4\ntrial";
    let png=STANDARD.decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/aV8AAAAASUVORK5CYII=")?;
    let (file, first) = incoming_file(40, "图纸.pdf", pdf);
    let (mut image, second) = incoming_file(41, "", &png);
    image["item_list"][0] =
        json!({"type":2,"image_item":{"media":image["item_list"][0]["file_item"]["media"]}});
    let mut voice = inbound(42, "");
    voice["item_list"][0] = json!({"type":3,"voice_item":{"text":"return-both"}});
    let (login, calls) = mock_media(|_| {
        vec![
            Reply::Json(200, json!({"get_updates_buf":"one","msgs":[file,image]})),
            first,
            second,
            Reply::Json(200, json!({"get_updates_buf":"two","msgs":[voice]})),
            Reply::Json(200, json!({"upload_param":"ticket-a"})),
            Reply::Upload("file-ref"),
            Reply::Json(200, json!({"ret":0})),
            Reply::Json(200, json!({"upload_param":"ticket-b"})),
            Reply::Upload("photo-ref"),
            Reply::Json(200, json!({"ret":0})),
        ]
    });
    let path = provision(dir.path(), &login)?;
    let codex = fake_codex(
        r#"
        $app=Receive-Rpc thread/start '"result":{"thread":{"id":"one"}}'
        $turn=Receive-Rpc turn/start '"result":{"turn":{"id":"job"}}'
        $body=$turn.input[0].text
        if (!$body.Contains('return-both') -or $turn.input.Count -ne 2 -or $turn.input[1].type -ne 'localImage') { throw 'bad batch' }
        $items=($body.Split([char]10)[-1] | ConvertFrom-Json).用户预先发送的资料
        $path=$items[0].路径
        $picture=$turn.input[1].path
        if ($items.Count -ne 2 -or ![IO.File]::Exists($path) -or ![IO.File]::Exists($picture)) { throw 'missing attachment' }
        $result='[[FILE:'+$path.Replace('\','/')+']][[FILE:'+$picture.Replace('\','/')+']]'
        Complete-Turn one job $result
    "#,
    )?;
    Trial::open(&path, None)?.run(codex, true)?;
    assert_eq!(receive(&calls).body["get_updates_buf"], "");
    for _ in 0..2 {
        assert!(receive(&calls).request.starts_with("GET /c2c/download"));
    }
    assert_eq!(receive(&calls).body["get_updates_buf"], "one");
    for (mode, item_type, size) in [(3, 4, pdf.len()), (1, 2, png.len())] {
        let meta = receive(&calls).body;
        assert_eq!(meta["media_type"], mode);
        assert_eq!(meta["rawsize"], size);
        assert!(receive(&calls).request.starts_with("POST /c2c/upload"));
        let card = receive(&calls).body;
        assert_eq!(card["msg"]["context_token"], "context-42");
        assert_eq!(card["msg"]["item_list"][0]["type"], item_type);
    }
    Ok(())
}

#[test]
fn trial_cannot_return_another_accounts_or_configuration_files() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (200, json!({"msgs":[inbound(9,"give-file")]})),
        (200, json!({"ret":0})),
    ]);
    let path = provision(dir.path(), &login)?;
    let codex = fake_codex(
        r#"
        $app=Receive-Rpc thread/start '"result":{"thread":{"id":"one"}}'
        $turn=Receive-Rpc turn/start '"result":{"turn":{"id":"job"}}'
        Complete-Turn one job ('[[FILE:'+$app.cwd.Replace('\','/')+'/../../trial.yaml]]')
    "#,
    )?;
    assert!(Trial::open(&path, None)?.run(codex, true).is_err());
    receive(&calls);
    assert!(sent(&calls, 9).contains("未完成"));
    Ok(())
}

#[test]
#[ignore = "Set BRIDGE_TEST_PYTHON to run the mock SDK process"]
fn independent_wechat_uses_its_own_thread_and_disabled_ilinks_context() -> Result<()> {
    let dir = tempdir()?;
    let (attachment, download) = incoming_file(70, "unrelated.txt", b"unrelated");
    let (login, calls) = mock_media(|_| {
        vec![
            Reply::Json(
                200,
                json!({"get_updates_buf":"received","msgs":[attachment]}),
            ),
            download,
            Reply::Json(200, json!({"msgs":[]})),
            Reply::Json(200, json!({"ret":0})),
            Reply::Json(
                200,
                json!({"get_updates_buf":"done","msgs":[inbound(71,"not a request")]}),
            ),
        ]
    });
    let path = provision(dir.path(), &login)?;
    let id = format!("ilink:{}:peer-a", account_id(&login.ilink_bot_id));
    let mut cfg: bridge::config::Config =
        bridge::config::Config::parse_raw(&fs::read_to_string(&path)?)?;
    cfg.wechat.account = "wxid_self".into();
    cfg.channel_mut(&id).unwrap().session.enabled = false;
    cfg.contacts[0].channels.push(bridge::model::Channel {
        id: "wxid_peer".into(),
        platform: bridge::model::Platform::WeChat,
        notifications: false,
        ..Default::default()
    });
    fs::write(&path, serde_yaml_ng::to_string(&cfg)?)?;
    let sessions = dir.path().join("state/sessions.json");
    fs::write(
        &sessions,
        serde_json::to_vec(&json!({
            "account":"wxid_self", "backend":"codex", "sessions":{id.clone():"on-hold","removed":"old"}
        }))?,
    )?;
    let script = dir.path().join("mock.py");
    fs::write(
        &script,
        r#"
import json, sys, time
from pathlib import Path
state = Path(json.loads(input())["state_dir"])
while not list(state.glob("ilink/accounts/*/cursor.json")):
    time.sleep(0.01)
for i, (kind, text) in enumerate([("图片",""), ("文本","check")], 1):
    event = {"event":"wechat","raw":{"username":"wxid_peer","sender_username":"wxid_peer","type":kind,"content":text,"local_id":i,"sort_seq":i}}
    if i == 1:
        event["media"] = {"0":{"type":"image","path":"thumb.jpg","quality":"缩略图"}}
    print(json.dumps(event))
ids = json.loads(input())["refresh"]
print(json.dumps({"event":"refreshed","updates":{ids[0]:{"type":"image","path":"full.jpg","quality":"原图"}}}))
sys.stdin.read()
"#,
    )?;
    let python = std::env::var_os("BRIDGE_TEST_PYTHON").unwrap();
    let mut trial = Trial::open(&path, None)?;
    trial.enable_wechat(Path::new(&python), &script)?;
    let codex = fake_codex(
        r#"
        $app = Receive-Rpc thread/start '"result":{"thread":{"id":"wx"}}'
        if (!$app.baseInstructions.Contains('wxid_peer')) { throw 'wrong owner' }
        $turn = Receive-Rpc turn/start '"result":{"turn":{"id":"job"}}'
        if (!$turn.input[0].text.StartsWith('check') -or $turn.input[0].text.Contains('unrelated') -or $turn.input[1].path -ne 'full.jpg') { throw 'wrong input' }
        Complete-Turn wx job ok
    "#,
    )?;
    trial.run(codex, true)?;
    assert!(receive(&calls).request.contains("/getupdates"));
    assert!(receive(&calls).request.contains("/download"));
    assert!(receive(&calls).request.contains("/getupdates"));
    assert_eq!(sent(&calls, 70), "ok");
    assert!(receive(&calls).request.contains("/getupdates"));
    let saved: Value = serde_json::from_slice(&fs::read(&sessions)?)?;
    assert_eq!(
        saved["sessions"],
        json!({id:"on-hold","removed":"old","wxid_peer":"wx"})
    );
    Ok(())
}

#[test]
#[ignore = "Set BRIDGE_TEST_PYTHON to run the mock SDK process"]
fn personal_materials_flow_to_the_bound_ilink_turn_only() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (200, json!({"get_updates_buf":"boot","msgs":[]})),
        (200, json!({"msgs":[inbound(90,"check-sample")]})),
        (200, json!({"ret":0})),
    ]);
    let path = provision(dir.path(), &login)?;
    let id = format!("ilink:{}:peer-a", account_id(&login.ilink_bot_id));
    bridge::pair::bind_wechat(
        dir.path(),
        "wxid_self_dir",
        "wxid_fixture_peer",
        &id,
        Some("测试员工"),
    )?;
    let python = std::env::var_os("BRIDGE_TEST_PYTHON").unwrap();
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/mock_wechat.py");
    let mut trial = Trial::open(&path, None)?;
    trial.enable_wechat(Path::new(&python), &script)?;
    let codex = fake_codex(
        r#"
        $null=Receive-Rpc thread/start '"result":{"thread":{"id":"one"}}'
        $turn=Receive-Rpc turn/start '"result":{"turn":{"id":"job"}}'
        $body=$turn.input[0].text
        if (!$body.StartsWith('check-sample') -or !$body.Contains('青松') -or !$body.Contains('原始合同.pdf') -or $body.Contains('群资料.docx')){ throw 'bad owner' }
        if ($turn.input[1].type -ne 'localImage' -or $turn.input.Count -ne 2) { throw 'missing native image' }
        Complete-Turn one job ok
    "#,
    )?;
    trial.run(codex, true)?;
    receive(&calls);
    receive(&calls);
    assert_eq!(sent(&calls, 90), "ok");
    Ok(())
}
