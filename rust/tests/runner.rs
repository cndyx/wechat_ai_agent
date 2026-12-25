#![cfg(windows)]

#[path = "common/codex.rs"]
mod codex_mock;
#[path = "common/ilink.rs"]
pub mod ilink_mock;

use anyhow::Result;
use bridge::{
    backend::BackendClient,
    ilink::{Login, account_id, save_login},
    model::{VIRTUAL_BRIEFING, VIRTUAL_SELF_OPS},
    opencode_client::OpenCodeClient,
    runner::{RunOptions, Runner},
    scheduler::{ControlRequest, VirtualStateFile, enqueue_control},
};
use codex_mock::fake_codex;
use ilink_mock::{Call, Reply, inbound, incoming_file, mock, mock_media};
use serde_json::{Value, json};
use std::{
    fs,
    io::{Read, Write},
    net::TcpListener,
    path::{Path, PathBuf},
    sync::mpsc::{self, Receiver},
    time::Duration,
};
use tempfile::tempdir;

fn provision(root: &Path, login: &Login) -> Result<PathBuf> {
    let account = account_id(&login.ilink_bot_id);
    let path = root.join("bridge.yaml");
    fs::create_dir(root.join("workspace"))?;
    save_login(&root.join("state/ilink/accounts").join(&account), login)?;
    fs::write(
        &path,
        format!(
            r#"state_dir: state
working_directory: workspace
roles:
  private: main-role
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
    calls.recv_timeout(Duration::from_secs(3)).unwrap()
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

fn once_opts() -> RunOptions {
    RunOptions {
        once: true,
        ..Default::default()
    }
}

#[test]
fn rejects_foreign_login_missing_workspace_and_second_runner() -> Result<()> {
    let dir = tempdir()?;
    let (login, _) = mock(vec![]);
    let path = provision(dir.path(), &login)?;
    let text = fs::read_to_string(&path)?;

    for (key, invalid) in [
        ("peer-a", "peer-b"),
        (
            "working_directory: workspace",
            "working_directory: missing_dir",
        ),
    ] {
        let modified = text.replace(key, invalid);
        fs::write(&path, modified)?;
        assert!(Runner::preflight(&path, None).is_err(), "{invalid}");
        assert!(Runner::open(&path, None).is_err(), "{invalid}");
    }

    fs::write(&path, text)?;
    let report = Runner::preflight(&path, None)?;
    assert_eq!(report.backend, "codex");
    assert_eq!(report.ilink_accounts, 1);
    assert!(!dir.path().join("state/relay.lock").exists());

    let first = Runner::open(&path, None)?;
    assert!(Runner::open(&path, None).is_err());
    drop(first);
    Runner::open(&path, None)?;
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
        if (!$app.baseInstructions.Contains('main-role')) { throw 'wrong instructions' }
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
    Runner::open(&path, None)?.run(BackendClient::Codex(codex), once_opts())?;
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
    Runner::open(&path, None)?.run(BackendClient::Codex(codex), once_opts())?;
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
    Runner::open(&path, None)?.run(BackendClient::Codex(codex), once_opts())?;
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
    let err = Runner::open(&path, None)?
        .run(BackendClient::Codex(codex), once_opts())
        .unwrap_err();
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
    let err = Runner::open(&path, None)?
        .run(BackendClient::Codex(codex), once_opts())
        .unwrap_err();
    assert!(!format!("{err:#}").contains("fake-private-value"));
    receive(&calls);
    let notice = sent(&calls, 10);
    assert!(notice.contains("无法启动模型对话") && !notice.contains("fake-private-value"));
    assert!(!dir.path().join("state/sessions.json").exists());
    Ok(())
}

#[test]
fn bind_uses_real_bind_guide_template_with_qr_even_when_session_is_disabled() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock_media(|_| {
        vec![
            Reply::Json(200, json!({"msgs":[inbound(9,"/bind")]})),
            Reply::Json(200, json!({"ret":0})), // part 1 text
            Reply::Json(200, json!({"upload_param":"ticket"})),
            Reply::Upload("card-ref"),
            Reply::Json(200, json!({"ret":0})), // part 2 QR image
            Reply::Json(200, json!({"ret":0})), // part 3 bind command line
        ]
    });
    let path = provision(dir.path(), &login)?;
    let mut cfg = bridge::config::Config::parse_raw(&fs::read_to_string(&path)?)?;
    cfg.contacts[0].channels[0].session.enabled = false;
    cfg.contacts[0].channels[0].notifications = false;
    let config = serde_yaml_ng::to_string(&cfg)?;
    fs::write(&path, &config)?;
    fs::write(dir.path().join("state/wechat-contact-qr.jpg"), b"test-card")?;

    Runner::open(&path, None)?.run(BackendClient::Codex(fake_codex("")?), once_opts())?;
    receive(&calls); // getupdates
    let mut texts = Vec::new();
    let mut saw_image = false;
    for _ in 0..5 {
        let call = receive(&calls);
        if call.request.contains("/sendmessage") {
            let item = &call.body["msg"]["item_list"][0];
            if item["type"] == 2 {
                saw_image = true;
            } else if let Some(text) = item["text_item"]["text"].as_str() {
                texts.push(text.to_owned());
            }
        }
    }
    assert!(saw_image, "expected QR card attachment from <wechat_bot.qr>");
    assert_eq!(texts.len(), 2, "expected 2 text parts around QR image");
    assert!(texts.iter().any(|t| t.contains("/bind ilink:")));
    assert_eq!(fs::read_to_string(path)?, config);
    assert!(!dir.path().join("state/sessions.json").exists());
    Ok(())
}

#[test]
fn user_templates_and_all_commands_take_full_effect_without_trial_overrides() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (
            200,
            json!({
                "ret": 0,
                "msgs": [
                    inbound(11, "/status"),
                    inbound(12, "/clear"),
                    inbound(13, "/help"),
                    inbound(14, "/prompt"),
                    inbound(15, "/unknown_cmd")
                ]
            }),
        ),
        (200, json!({"ret":0,"message_id":109})),
        (200, json!({"ret":0,"message_id":110})),
        (200, json!({"ret":0,"message_id":111})),
        (200, json!({"ret":0,"message_id":112})),
        (200, json!({"ret":0,"message_id":113})),
    ]);
    let path = provision(dir.path(), &login)?;
    let mut cfg = bridge::config::Config::parse_raw(&fs::read_to_string(&path)?)?;
    cfg.templates
        .insert("clear_ilink".into(), "自定义清空提示".into());
    cfg.templates
        .insert("command_unknown".into(), "未知命令自定义提示".into());
    fs::write(&path, serde_yaml_ng::to_string(&cfg)?)?;

    Runner::open(&path, None)?.run(BackendClient::Codex(fake_codex("")?), once_opts())?;
    receive(&calls);
    let status = sent(&calls, 11);
    assert!(status.contains("Codex") && status.contains("/bind"));
    assert_eq!(sent(&calls, 12), "自定义清空提示");
    let help = sent(&calls, 13);
    assert!(help.contains("/new") && help.contains("/bind") && help.contains("/prompt"));
    let prompt_reply = sent(&calls, 14);
    assert!(prompt_reply.contains("main-role"));
    assert_eq!(sent(&calls, 15), "未知命令自定义提示");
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
    let err = Runner::open(&path, None)?
        .run(
            BackendClient::Codex(fake_codex("")?),
            RunOptions {
                once: false,
                ..Default::default()
            },
        )
        .unwrap_err();
    assert!(err.to_string().contains("getupdates"));
    assert_eq!(receive(&calls).body["get_updates_buf"], "");
    assert!(sent(&calls, 14).contains("Codex"));
    assert_eq!(receive(&calls).body["get_updates_buf"], "first");
    assert!(sent(&calls, 15).contains("/new"));
    assert_eq!(receive(&calls).body["get_updates_buf"], "second");
    Runner::open(&path, None)?;
    Ok(())
}

#[test]
fn staged_file_and_photo_reach_one_voice_turn_and_return_to_its_context() -> Result<()> {
    use base64::{Engine, engine::general_purpose::STANDARD};
    let dir = tempdir()?;
    let pdf = b"%PDF-1.4\nmainline";
    let png = STANDARD.decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/aV8AAAAASUVORK5CYII=",
    )?;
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
        $result='<bridge:file path=\"'+$path.Replace('\','/')+'\"/><bridge:file path=\"'+$picture.Replace('\','/')+'\"/>'
        Complete-Turn one job $result
    "#,
    )?;
    Runner::open(&path, None)?.run(BackendClient::Codex(codex), once_opts())?;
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
fn runner_cannot_return_configuration_or_state_files() -> Result<()> {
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
        Complete-Turn one job ('<bridge:file path=\"'+$app.cwd.Replace('\','/')+'/../bridge.yaml\"/>')
    "#,
    )?;
    assert!(
        Runner::open(&path, None)?
            .run(BackendClient::Codex(codex), once_opts())
            .is_err()
    );
    receive(&calls);
    assert!(sent(&calls, 9).contains("未完成"));
    Ok(())
}

#[test]
fn virtual_channels_deliver_single_cc_and_respect_no_reply_and_control_reset() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![(200, json!({"ret":0,"message_id":301}))]);
    let path = provision(dir.path(), &login)?;
    let account = account_id(&login.ilink_bot_id);
    let ilink_id = format!("ilink:{account}:peer-a");

    let mut cfg = bridge::config::Config::parse_raw(&fs::read_to_string(&path)?)?;
    for vc in &mut cfg.virtual_channels {
        vc.session.enabled = true;
        vc.cc_to = ilink_id.clone();
    }
    fs::write(&path, serde_yaml_ng::to_string(&cfg)?)?;

    let codex = fake_codex(
        r#"
        $b = Receive-Rpc thread/start '"result":{"thread":{"id":"v-brief"}}'
        $bt = Receive-Rpc turn/start '"result":{"turn":{"id":"t1"}}'
        Complete-Turn v-brief t1 '今日进展：主线架构已落地'
        $o = Receive-Rpc thread/start '"result":{"thread":{"id":"v-ops"}}'
        $ot = Receive-Rpc turn/start '"result":{"turn":{"id":"t2"}}'
        Complete-Turn v-ops t2 '<bridge:no_reply/>'
    "#,
    )?;
    Runner::open(&path, None)?.run(
        BackendClient::Codex(codex),
        RunOptions {
            once: true,
            virtual_only: true,
            initial_virtual: vec![
                (VIRTUAL_BRIEFING.into(), "手动测试简报".into()),
                (VIRTUAL_SELF_OPS.into(), "手动测试巡检".into()),
            ],
            ..Default::default()
        },
    )?;

    // Only briefing should deliver a CC message; self-ops returned <bridge:no_reply/>.
    let cc = receive(&calls);
    assert!(cc.request.contains("/sendmessage"));
    let text = cc.body["msg"]["item_list"][0]["text_item"]["text"]
        .as_str()
        .unwrap();
    assert!(text.contains("📊"));
    assert!(text.contains("每日简报"));
    assert!(text.contains("主线架构已落地"));

    // Virtual session bindings persisted in sessions.json.
    let sessions: Value = serde_json::from_slice(&fs::read(dir.path().join("state/sessions.json"))?)?;
    assert_eq!(sessions["sessions"][VIRTUAL_BRIEFING], "v-brief");
    assert_eq!(sessions["sessions"][VIRTUAL_SELF_OPS], "v-ops");

    // Virtual run status persisted in virtual_state.json.
    let vstate = VirtualStateFile::load(&dir.path().join("state"))?;
    assert_eq!(vstate.channels[VIRTUAL_BRIEFING].last_status, "ok");
    assert_eq!(vstate.channels[VIRTUAL_BRIEFING].delivery_count, 1);
    assert_eq!(vstate.channels[VIRTUAL_SELF_OPS].last_status, "silent");
    assert_eq!(vstate.channels[VIRTUAL_SELF_OPS].delivery_count, 0);

    // Control queue reset archives and removes the virtual session binding.
    enqueue_control(
        &dir.path().join("state"),
        &ControlRequest::ResetSession {
            id: VIRTUAL_BRIEFING.into(),
        },
    )?;
    let codex = fake_codex(
        r#"
        $arc = Receive-Rpc thread/archive '"result":{}'
        if ($arc.threadId -ne 'v-brief') { throw 'wrong archive id' }
    "#,
    )?;
    Runner::open(&path, None)?.run(
        BackendClient::Codex(codex),
        RunOptions {
            once: true,
            virtual_only: true,
            ..Default::default()
        },
    )?;
    let sessions: Value = serde_json::from_slice(&fs::read(dir.path().join("state/sessions.json"))?)?;
    assert!(sessions["sessions"].get(VIRTUAL_BRIEFING).is_none());
    assert_eq!(sessions["sessions"][VIRTUAL_SELF_OPS], "v-ops");
    Ok(())
}

#[test]
fn runner_works_end_to_end_with_opencode_http_sse_backend() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (
            200,
            json!({"ret":0,"get_updates_buf":"oc-1","msgs":[inbound(20,"hello-opencode")]}),
        ),
        (200, json!({"ret":0,"message_id":201})),
    ]);
    let path = provision(dir.path(), &login)?;
    let mut cfg = bridge::config::Config::parse_raw(&fs::read_to_string(&path)?)?;
    cfg.backend = "opencode".into();
    cfg.model = "openai/gpt-5".into();
    fs::write(&path, serde_yaml_ng::to_string(&cfg)?)?;

    let listener = TcpListener::bind("127.0.0.1:0")?;
    let addr = listener.local_addr()?;
    let (sse_tx, sse_rx) = mpsc::channel::<String>();
    let server = std::thread::spawn(move || {
        let mut sse_rx = Some(sse_rx);
        for mut stream in listener.incoming().flatten() {
            let mut data = Vec::new();
            let mut buf = [0u8; 2048];
            let mut header_end = None;
            let mut content_len = 0usize;
            while let Ok(n) = stream.read(&mut buf) {
                if n == 0 {
                    break;
                }
                data.extend_from_slice(&buf[..n]);
                if header_end.is_none()
                    && let Some(pos) = data.windows(4).position(|w| w == b"\r\n\r\n")
                {
                    header_end = Some(pos + 4);
                    let headers = String::from_utf8_lossy(&data[..pos]);
                    for line in headers.lines() {
                        if let Some((k, v)) = line.split_once(':')
                            && k.eq_ignore_ascii_case("content-length")
                        {
                            content_len = v.trim().parse().unwrap_or(0);
                        }
                    }
                }
                if let Some(end) = header_end
                    && data.len() >= end + content_len
                {
                    break;
                }
            }
            let first = String::from_utf8_lossy(&data)
                .lines()
                .next()
                .unwrap_or("")
                .to_owned();
            if first.starts_with("GET /api/event ") {
                let rx = sse_rx.take();
                std::thread::spawn(move || {
                    let _ = stream.write_all(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n",
                    );
                    let _ = stream.flush();
                    if let Some(rx) = rx {
                        while let Ok(line) = rx.recv() {
                            if stream.write_all(line.as_bytes()).is_err()
                                || stream.flush().is_err()
                            {
                                break;
                            }
                        }
                    }
                });
            } else if first.starts_with("POST /api/session ") {
                let body = r#"{"id":"oc-thread-1"}"#;
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.flush();
            } else if first.starts_with("POST /api/session/oc-thread-1/prompt ") {
                let body = r#"{"ok":true}"#;
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.flush();
                let _ = sse_tx.send(
                    "data: {\"type\":\"session.text.ended\",\"data\":{\"sessionID\":\"oc-thread-1\",\"text\":\"opencode-reply\"}}\n\n".into(),
                );
                let _ = sse_tx.send(
                    "data: {\"type\":\"session.execution.succeeded\",\"data\":{\"sessionID\":\"oc-thread-1\"}}\n\n".into(),
                );
                break;
            }
        }
    });

    let oc = OpenCodeClient::connect_url(&format!("http://{addr}"), Duration::from_secs(3))?;
    Runner::open(&path, None)?.run(BackendClient::OpenCode(oc), once_opts())?;
    receive(&calls); // getupdates
    assert_eq!(sent(&calls, 20), "opencode-reply");

    let sessions: Value = serde_json::from_slice(&fs::read(dir.path().join("state/sessions.json"))?)?;
    assert_eq!(sessions["backend"], "opencode");
    let account = account_id(&login.ilink_bot_id);
    assert_eq!(
        sessions["sessions"][format!("ilink:{account}:peer-a")],
        "oc-thread-1"
    );
    let _ = server.join();
    Ok(())
}

#[test]
fn hot_reload_updates_templates_and_model_live_and_survives_invalid_yaml() -> Result<()> {
    let dir = tempdir()?;
    let listener = TcpListener::bind("127.0.0.1:0")?;
    let login = ilink_mock::login(&format!("http://{}", listener.local_addr()?));
    let path = provision(dir.path(), &login)?;
    let mut cfg = bridge::config::Config::parse_raw(&fs::read_to_string(&path)?)?;
    cfg.templates
        .insert("clear_ilink".into(), "旧清空提示".into());
    let mut yaml = serde_yaml_ng::to_string(&cfg)?;
    yaml.push_str("model: \"\"\n");
    fs::write(&path, yaml)?;

    let path_for_mock = path.clone();
    let state_dir_for_mock = dir.path().join("state");
    let (tx, calls) = mpsc::channel::<(String, Value)>();
    let server = std::thread::spawn(move || {
        let mut polls = 0usize;
        let mut sends = 0usize;
        for mut stream in listener.incoming().flatten() {
            let mut data = Vec::new();
            let mut buf = [0u8; 2048];
            let mut header_end = None;
            let mut content_len = 0usize;
            while let Ok(n) = stream.read(&mut buf) {
                if n == 0 {
                    break;
                }
                data.extend_from_slice(&buf[..n]);
                if header_end.is_none()
                    && let Some(pos) = data.windows(4).position(|w| w == b"\r\n\r\n")
                {
                    header_end = Some(pos + 4);
                    let headers = String::from_utf8_lossy(&data[..pos]);
                    for line in headers.lines() {
                        if let Some((k, v)) = line.split_once(':')
                            && k.eq_ignore_ascii_case("content-length")
                        {
                            content_len = v.trim().parse().unwrap_or(0);
                        }
                    }
                }
                if let Some(end) = header_end
                    && data.len() >= end + content_len
                {
                    break;
                }
            }
            let req_line = String::from_utf8_lossy(&data)
                .lines()
                .next()
                .unwrap_or("")
                .to_owned();
            let body: Value = header_end
                .and_then(|end| serde_json::from_slice(&data[end..end + content_len]).ok())
                .unwrap_or(Value::Null);
            let _ = tx.send((req_line.clone(), body));
            let mut stop_after = false;
            let reply = if req_line.contains("/getupdates") {
                polls += 1;
                match polls {
                    1 => json!({"ret":0,"get_updates_buf":"c1","msgs":[inbound(51,"/clear")]}),
                    2 => {
                        let text = fs::read_to_string(&path_for_mock).unwrap();
                        let updated = text
                            .replace("旧清空提示", "新热更新提示")
                            .replace("model: \"\"", "model: gpt-5.4");
                        fs::write(&path_for_mock, updated).unwrap();
                        enqueue_control(&state_dir_for_mock, &ControlRequest::ReloadConfig)
                            .unwrap();
                        std::thread::sleep(Duration::from_millis(120));
                        json!({"ret":0,"get_updates_buf":"c2","msgs":[inbound(52,"/clear")]})
                    }
                    3 => {
                        fs::write(&path_for_mock, "invalid: [yaml").unwrap();
                        enqueue_control(&state_dir_for_mock, &ControlRequest::ReloadConfig)
                            .unwrap();
                        std::thread::sleep(Duration::from_millis(120));
                        json!({"ret":0,"get_updates_buf":"c3","msgs":[inbound(53,"hi-after-reload")]})
                    }
                    _ if sends < 3 => json!({"ret":0,"get_updates_buf":"c3","msgs":[]}),
                    _ => {
                        stop_after = true;
                        json!({"ret":-14})
                    }
                }
            } else if req_line.contains("/sendmessage") {
                sends += 1;
                json!({"ret":0,"message_id":999})
            } else {
                json!({"ret":0})
            };
            let body = serde_json::to_vec(&reply).unwrap();
            let _ = write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            );
            let _ = stream.write_all(&body);
            let _ = stream.flush();
            if stop_after {
                break;
            }
        }
    });

    let codex = fake_codex(
        r#"
        $app = Receive-Rpc thread/start '"result":{"thread":{"id":"hot"}}'
        if ($app.model -ne 'gpt-5.4') { throw ('wrong hot model: ' + $app.model) }
        $turn = Receive-Rpc turn/start '"result":{"turn":{"id":"t1"}}'
        if ($turn.model -ne 'gpt-5.4') { throw ('wrong turn model: ' + $turn.model) }
        Complete-Turn hot t1 reloaded-ok
    "#,
    )?;

    let err = Runner::open(&path, None)?
        .run(
            BackendClient::Codex(codex),
            RunOptions {
                once: false,
                ..Default::default()
            },
        )
        .unwrap_err();
    assert!(err.to_string().contains("getupdates"));
    let _ = server.join();

    let sent_texts: Vec<String> = calls
        .try_iter()
        .filter(|(req, _)| req.contains("/sendmessage"))
        .map(|(_, body)| {
            body["msg"]["item_list"][0]["text_item"]["text"]
                .as_str()
                .unwrap()
                .to_owned()
        })
        .collect();
    assert_eq!(sent_texts, vec!["旧清空提示", "新热更新提示", "reloaded-ok"]);
    Ok(())
}

#[test]
fn self_service_model_tiers_flash_medium_ultra_persist_and_apply_to_turns() -> Result<()> {
    let dir = tempdir()?;
    let (login, calls) = mock(vec![
        (
            200,
            json!({
                "ret": 0,
                "get_updates_buf": "m1",
                "msgs": [
                    inbound(60, "/m"),
                    inbound(61, "/m快速"),
                    inbound(62, "fast-question")
                ]
            }),
        ),
        (200, json!({"ret":0,"message_id":601})),
        (200, json!({"ret":0,"message_id":602})),
        (200, json!({"ret":0,"message_id":603})),
        (
            200,
            json!({
                "ret": 0,
                "get_updates_buf": "m2",
                "msgs": [
                    inbound(63, "/m深度"),
                    inbound(64, "deep-question")
                ]
            }),
        ),
        (200, json!({"ret":0,"message_id":604})),
        (200, json!({"ret":0,"message_id":605})),
        (
            200,
            json!({
                "ret": 0,
                "get_updates_buf": "m3",
                "msgs": [
                    inbound(65, "/new")
                ]
            }),
        ),
        (200, json!({"ret":0,"message_id":606})),
        (200, json!({"ret":0,"message_id":607})),
    ]);
    let path = provision(dir.path(), &login)?;
    let mut cfg = bridge::config::Config::parse_raw(&fs::read_to_string(&path)?)?;
    cfg.model = "gpt-6.2-astra".into();
    cfg.reasoning_effort = "medium".into();
    cfg.model_tiers.flash.model = "gpt-6-luna".into();
    cfg.model_tiers.flash.reasoning_effort = "low".into();
    cfg.model_tiers.ultra.model = "gpt-6.3-astra".into();
    cfg.model_tiers.ultra.reasoning_effort = "xhigh".into();
    fs::write(&path, serde_yaml_ng::to_string(&cfg)?)?;

    let codex1 = fake_codex(
        r#"
        $app = Receive-Rpc thread/start '"result":{"thread":{"id":"tier-t"}}'
        if ($app.model -ne 'gpt-6-luna') { throw ('expected flash model, got ' + $app.model) }
        $turn = Receive-Rpc turn/start '"result":{"turn":{"id":"1"}}'
        if ($turn.model -ne 'gpt-6-luna' -or $turn.effort -ne 'low') { throw 'wrong flash turn params' }
        Complete-Turn tier-t 1 flash-ok
    "#,
    )?;
    Runner::open(&path, None)?.run(BackendClient::Codex(codex1), once_opts())?;
    receive(&calls); // getupdates m1
    assert!(sent(&calls, 60).contains("/m快速"));
    assert!(sent(&calls, 61).contains("flash（快速）"));
    assert_eq!(sent(&calls, 62), "flash-ok");

    let account = account_id(&login.ilink_bot_id);
    let ch_id = format!("ilink:{account}:peer-a");
    let saved: Value = serde_json::from_slice(&fs::read(dir.path().join("state/sessions.json"))?)?;
    assert_eq!(saved["tiers"][&ch_id], "flash");

    let codex2 = fake_codex(
        r#"
        $app = Receive-Rpc thread/resume '"result":{"thread":{"id":"tier-t"}}'
        if ($app.model -ne 'gpt-6.3-astra') { throw ('expected ultra model, got ' + $app.model) }
        $turn = Receive-Rpc turn/start '"result":{"turn":{"id":"2"}}'
        if ($turn.model -ne 'gpt-6.3-astra' -or $turn.effort -ne 'xhigh') { throw 'wrong ultra turn params' }
        Complete-Turn tier-t 2 ultra-ok
    "#,
    )?;
    Runner::open(&path, None)?.run(BackendClient::Codex(codex2), once_opts())?;
    receive(&calls); // getupdates m2
    assert!(sent(&calls, 63).contains("ultra（深度）"));
    assert_eq!(sent(&calls, 64), "ultra-ok");

    let saved: Value = serde_json::from_slice(&fs::read(dir.path().join("state/sessions.json"))?)?;
    assert_eq!(saved["tiers"][&ch_id], "ultra");

    // /new preserves the ultra tier and uses the tier's configured model & effort.
    let codex3 = fake_codex(
        r#"
        Receive-Rpc thread/archive '"result":{}' | Out-Null
        $app = Receive-Rpc thread/start '"result":{"thread":{"id":"tier-t2"}}'
        if ($app.model -ne 'gpt-6.3-astra') { throw ('expected ultra model on /new, got ' + $app.model) }
        $turn = Receive-Rpc turn/start '"result":{"turn":{"id":"3"}}'
        if ($turn.model -ne 'gpt-6.3-astra' -or $turn.effort -ne 'xhigh') { throw ('expected xhigh effort on /new, got ' + $turn.effort) }
        Complete-Turn tier-t2 3 welcome-ok
    "#,
    )?;
    Runner::open(&path, None)?.run(BackendClient::Codex(codex3), once_opts())?;
    receive(&calls); // getupdates m3
    assert_eq!(sent(&calls, 65), "guide");
    assert_eq!(sent(&calls, 65), "welcome-ok");
    let saved: Value = serde_json::from_slice(&fs::read(dir.path().join("state/sessions.json"))?)?;
    assert_eq!(saved["tiers"][&ch_id], "ultra");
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
    let mut runner = Runner::open(&path, None)?;
    runner.enable_wechat(Path::new(&python), &script)?;
    let codex = fake_codex(
        r#"
        $app = Receive-Rpc thread/start '"result":{"thread":{"id":"wx"}}'
        if (!$app.baseInstructions.Contains('wxid_peer')) { throw 'wrong owner' }
        $turn = Receive-Rpc turn/start '"result":{"turn":{"id":"job"}}'
        if (!$turn.input[0].text.StartsWith('check') -or $turn.input[0].text.Contains('unrelated') -or $turn.input[1].path -ne 'full.jpg') { throw 'wrong input' }
        Complete-Turn wx job ok
    "#,
    )?;
    runner.run(BackendClient::Codex(codex), once_opts())?;
    let mut recorded = Vec::new();
    while let Ok(call) = calls.recv_timeout(Duration::from_millis(200)) {
        recorded.push(call);
    }
    assert!(recorded.iter().any(|c| c.request.contains("/getupdates")));
    assert!(recorded.iter().any(|c| c.request.contains("/download")));
    let reply = recorded
        .iter()
        .find(|c| c.request.contains("/sendmessage"))
        .expect("expected /sendmessage for independent wechat turn");
    assert_eq!(reply.body["msg"]["to_user_id"], "peer-a");
    assert_eq!(reply.body["msg"]["context_token"], "context-70");
    assert_eq!(
        reply.body["msg"]["item_list"][0]["text_item"]["text"],
        "ok"
    );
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
    let mut runner = Runner::open(&path, None)?;
    runner.enable_wechat(Path::new(&python), &script)?;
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
    runner.run(BackendClient::Codex(codex), once_opts())?;
    receive(&calls);
    receive(&calls);
    assert_eq!(sent(&calls, 90), "ok");
    Ok(())
}
