#![cfg(windows)]

#[path = "common/codex.rs"]
mod codex_mock;
#[path = "common/ilink.rs"]
pub mod ilink_mock;

use anyhow::Result;
use bridge::{
    config::Config,
    ilink::{Login, account_id, save_login},
    state::State,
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

struct Peer {
    tag: &'static str,
    login: Login,
    account: String,
    calls: Receiver<Call>,
}

impl Peer {
    fn new(tag: &'static str, replies: Vec<(u16, Value)>) -> Self {
        Self::with_server(tag, mock(replies))
    }

    fn with_server(tag: &'static str, (mut login, calls): (Login, Receiver<Call>)) -> Self {
        login.ilink_bot_id = format!("mock-bot-{tag}");
        login.bot_token = format!("mock-token-{tag}");
        login.ilink_user_id = format!("peer-{tag}");
        let account = account_id(&login.ilink_bot_id);
        Self {
            tag,
            login,
            account,
            calls,
        }
    }

    fn batches(tag: &'static str, rounds: u64) -> Self {
        let mut replies = vec![];
        for n in 1..=rounds {
            // Message IDs intentionally collide between accounts.
            let mut msg = inbound(n, &format!("request-{tag}-{n}"));
            msg["from_user_id"] = json!(format!("peer-{tag}"));
            msg["context_token"] = json!(format!("context-{tag}-{n}"));
            replies.push((
                200,
                json!({"ret":0,"get_updates_buf":format!("cursor-{tag}-{n}"),"msgs":[msg]}),
            ));
            replies.push((200, json!({"ret":0,"message_id":100+n})));
        }
        Self::new(tag, replies)
    }

    fn id(&self) -> String {
        format!("ilink:{}:{}", self.account, self.login.ilink_user_id)
    }

    fn request(&self, endpoint: &str) -> Result<Value> {
        let call = self.calls.recv_timeout(Duration::from_secs(2))?;
        assert!(call.request.contains(endpoint));
        assert_eq!(
            call.headers["authorization"],
            format!("Bearer {}", self.login.bot_token)
        );
        Ok(call.body)
    }

    fn reply(&self, round: u64) -> Result<String> {
        let poll = self.request("/getupdates")?;
        let cursor = if round == 1 {
            String::new()
        } else {
            format!("cursor-{}-{}", self.tag, round - 1)
        };
        assert_eq!(poll["get_updates_buf"], cursor);
        let sent = self.request("/sendmessage")?;
        let msg = &sent["msg"];
        assert_eq!(msg["to_user_id"], self.login.ilink_user_id);
        assert_eq!(
            msg["context_token"],
            format!("context-{}-{round}", self.tag)
        );
        Ok(msg["item_list"][0]["text_item"]["text"]
            .as_str()
            .unwrap()
            .to_owned())
    }
}

fn provision(root: &Path, peers: [&Peer; 2]) -> Result<PathBuf> {
    fs::create_dir(root.join("workspace"))?;
    let mut contacts = vec![];
    for peer in peers {
        save_login(
            &root.join("state/ilink/accounts").join(&peer.account),
            &peer.login,
        )?;
        contacts.push(json!({
            "id": format!("person-{}", peer.tag),
            "name": peer.tag,
            "kind": "person",
            "channels": [{"id": peer.id(), "platform": "ilink"}]
        }));
    }
    let path = root.join("trial.yaml");
    fs::write(
        &path,
        serde_yaml_ng::to_string(&json!({
            "state_dir":"state", "working_directory":"workspace",
            "contacts":contacts
        }))?,
    )?;
    Ok(path)
}

// No listener, Codex process or HTTP requests.
fn provision_live(root: &Path) -> Result<(PathBuf, PathBuf)> {
    let [a, b] = ["a", "b"].map(|tag| {
        Peer::with_server(
            tag,
            (
                ilink_mock::login(bridge::ilink::BASE_URL),
                std::sync::mpsc::channel().1,
            ),
        )
    });
    let trial = provision(root, [&a, &b])?;
    let mut config: Config = Config::parse_raw(&fs::read_to_string(trial)?)?;
    config.wechat.account = "wxid_mock".into();
    config
        .virtual_channel_mut(bridge::model::VIRTUAL_BRIEFING)
        .unwrap()
        .cc_to = a.id();
    let path = root.join("config.wecom.yaml");
    fs::write(&path, serde_yaml_ng::to_string(&config)?)?;
    let templates = root.join("templates.yaml");
    fs::write(&templates, bridge::templates::Catalog::global().export_flat_yaml())?;
    let mut sessions = json!({"account":"wxid_mock","backend":"codex","sessions":{}});
    for peer in [&a, &b] {
        sessions["sessions"][peer.id()] = json!(format!("thread-{}", peer.tag));
        let dir = root.join("state/ilink/accounts").join(&peer.account);
        fs::write(
            dir.join("cursor.json"),
            serde_json::to_vec(
                &json!({"bot_id":peer.login.ilink_bot_id,"cursor":format!("cursor-{}",peer.tag)}),
            )?,
        )?;
    }
    fs::write(
        root.join("state/sessions.json"),
        serde_json::to_vec(&sessions)?,
    )?;
    Ok((path, templates))
}

#[test]
fn preflight_is_read_only_and_takeover_holds_the_python_lock() -> Result<()> {
    let dir = tempdir()?;
    let (path, templates) = provision_live(dir.path())?;
    let cfg = Config::load(&path)?;
    let lock = cfg.state_dir.join("relay.lock");
    let sessions = cfg.state_dir.join("sessions.json");
    let before = fs::read(&sessions)?;
    Trial::preflight(&path, &templates)?;
    assert!(!lock.exists());
    assert!(!cfg.state_dir.join("trial.lock").exists());
    assert!(fs::read_dir(&cfg.working_directory)?.next().is_none());
    assert_eq!(fs::read(&sessions)?, before);

    let python = fs::File::create(&lock)?;
    python.try_lock()?;
    Trial::preflight(&path, &templates)?;
    assert!(Trial::takeover(&path, &templates).is_err());
    drop(python);
    let live = Trial::takeover(&path, &templates)?;
    let other = fs::OpenOptions::new().write(true).open(&lock)?;
    assert!(other.try_lock().is_err());
    drop(live);
    other.try_lock()?;
    assert!(fs::read_dir(&cfg.working_directory)?.next().is_none());
    assert_eq!(fs::read(sessions)?, before);
    Ok(())
}

#[test]
fn takeover_does_not_reset_or_drop_existing_sessions() -> Result<()> {
    let dir = tempdir()?;
    let (path, templates) = provision_live(dir.path())?;
    let sessions = dir.path().join("state/sessions.json");
    let saved: Value = serde_json::from_slice(&fs::read(&sessions)?)?;
    for field in ["account", "backend"] {
        let mut invalid = saved.clone();
        match field {
            "account" => invalid[field] = json!("another-account"),
            _ => invalid[field] = json!("opencode"),
        }
        let bytes = serde_json::to_vec(&invalid)?;
        fs::write(&sessions, &bytes)?;
        assert!(Trial::preflight(&path, &templates).is_err(), "{field}");
        assert!(Trial::takeover(&path, &templates).is_err(), "{field}");
        assert_eq!(fs::read(&sessions)?, bytes);
    }
    fs::remove_file(&sessions)?;
    assert!(Trial::takeover(&path, &templates).is_err());
    assert!(!sessions.exists());
    Ok(())
}

#[test]
fn takeover_allows_removed_and_inactive_bindings_and_skips_unbound_wechat() -> Result<()> {
    let dir = tempdir()?;
    let (path, templates) = provision_live(dir.path())?;
    let sessions = dir.path().join("state/sessions.json");
    let mut saved: Value = serde_json::from_slice(&fs::read(&sessions)?)?;
    saved["sessions"]["unconfigured-source"] = json!("thread-to-protect");
    saved["sessions"]["wxid_unbound"] = json!("thread-on-hold");
    saved["sessions"]["123@chatroom"] = json!("thread-group");
    saved["sessions"]["wecom:operator"] = json!("thread-wecom");
    saved["sessions"]["wecom:group:ops"] = json!("thread-ops");
    let bytes = serde_json::to_vec(&saved)?;
    fs::write(&sessions, &bytes)?;
    let mut cfg = Config::parse_raw(&fs::read_to_string(&path)?)?;
    cfg.contacts[0].channels[0].session.enabled = false;
    cfg.contacts.push(bridge::model::Contact {
        id: "person-unbound".into(),
        name: "待绑定".into(),
        kind: bridge::model::ContactKind::Person,
        channels: vec![bridge::model::Channel {
            id: "wxid_unbound".into(),
            platform: bridge::model::Platform::WeChat,
            notifications: false,
            ..Default::default()
        }],
    });
    cfg.wechat.group_reply_to = "wecom:group:ops".into();
    cfg.contacts.push(bridge::model::Contact {
        id: "group-wx".into(),
        name: "123@chatroom".into(),
        kind: bridge::model::ContactKind::Group,
        channels: vec![bridge::model::Channel {
            id: "123@chatroom".into(),
            platform: bridge::model::Platform::WeChat,
            session: bridge::model::SessionConfig {
                enabled: false,
                ..Default::default()
            },
            notifications: false,
            ..Default::default()
        }],
    });
    cfg.contacts.push(bridge::model::Contact {
        id: "person-wecom".into(),
        name: "wecom:operator".into(),
        kind: bridge::model::ContactKind::Person,
        channels: vec![bridge::model::Channel {
            id: "wecom:operator".into(),
            platform: bridge::model::Platform::WeCom,
            session: bridge::model::SessionConfig {
                enabled: false,
                ..Default::default()
            },
            ..Default::default()
        }],
    });
    cfg.contacts.push(bridge::model::Contact {
        id: "group-wecom".into(),
        name: "wecom:group:ops".into(),
        kind: bridge::model::ContactKind::Group,
        channels: vec![bridge::model::Channel {
            id: "wecom:group:ops".into(),
            platform: bridge::model::Platform::WeCom,
            session: bridge::model::SessionConfig {
                enabled: false,
                ..Default::default()
            },
            ..Default::default()
        }],
    });
    fs::write(&path, serde_yaml_ng::to_string(&cfg)?)?;
    Trial::preflight(&path, &templates)?;
    fs::File::create(dir.path().join("state/relay.lock"))?;
    let mut live = Trial::takeover(&path, &templates)?;
    let missing = dir.path().join("does-not-exist");
    live.enable_wechat(&missing, &missing)?;
    assert_eq!(fs::read(sessions)?, bytes);
    let state = State::load(&Config::load(&path)?)?;
    assert_eq!(state.bindings.len(), 1);
    assert_eq!(state.bindings.values().next().unwrap(), "thread-b");
    let mut restored = Config::load(&path)?;
    for contact in &mut restored.contacts {
        for ch in &mut contact.channels {
            ch.session.enabled = true;
        }
    }
    let state = State::load(&restored)?;
    assert_eq!(state.bindings["123@chatroom"], "thread-group");
    assert_eq!(state.bindings["wecom:operator"], "thread-wecom");
    assert_eq!(state.bindings["wecom:group:ops"], "thread-ops");
    Ok(())
}

#[test]
fn takeover_requires_the_saved_cursor_of_each_login() -> Result<()> {
    let dir = tempdir()?;
    let (path, templates) = provision_live(dir.path())?;
    let cfg = Config::load(&path)?;
    let cursor = cfg
        .state_dir
        .join("ilink/accounts")
        .join(cfg.contacts[1].channels[0].ilink_account().unwrap())
        .join("cursor.json");
    let mut data: Value = serde_json::from_slice(&fs::read(&cursor)?)?;
    data["bot_id"] = json!("mock-bot-a");
    let bytes = serde_json::to_vec(&data)?;
    fs::write(&cursor, &bytes)?;
    assert!(Trial::preflight(&path, &templates).is_err());
    assert!(Trial::takeover(&path, &templates).is_err());
    assert_eq!(fs::read(&cursor)?, bytes);
    fs::remove_file(&cursor)?;
    assert!(Trial::takeover(&path, &templates).is_err());
    assert!(!cursor.exists());
    Ok(())
}

// Either poller can win the race. Derive native threads from the per-account
// workspace, hold both turns open, then finish them in reverse start order.
const INTERLEAVE: &str = r#"
    $threads = @()
    $answers = @()
    foreach ($i in 1..2) {
        $open = [Console]::ReadLine() | ConvertFrom-Json
        if ($open.method -ne 'thread/MODE') { throw 'wrong thread operation' }
        $thread = 'native-' + [IO.Path]::GetFileName($open.params.cwd)
        if ($open.method -eq 'thread/resume' -and $open.params.threadId -ne $thread) {
            throw 'resumed the wrong thread'
        }
        [Console]::WriteLine('{"id":' + $open.id + ',"result":{"thread":{"id":"' + $thread + '"}}}')
        $turn = Receive-Rpc turn/start '"result":{"turn":{"id":"shared"}}'
        if ($turn.threadId -ne $thread) { throw 'wrong turn owner' }
        $threads += $thread
        $answers += ('answer-' + $turn.input[0].text)
    }
    Complete-Turn $threads[1] shared $answers[1]
    Complete-Turn $threads[0] shared $answers[0]
"#;

#[test]
fn interleaved_replies_and_restart_keep_context_thread_and_cursor_per_account() -> Result<()> {
    let dir = tempdir()?;
    let a = Peer::batches("a", 2);
    let b = Peer::batches("b", 2);
    let path = provision(dir.path(), [&a, &b])?;
    let cfg = Config::load(&path)?;
    for (round, mode) in [(1, "start"), (2, "resume")] {
        let codex = fake_codex(&INTERLEAVE.replace("MODE", mode))?;
        Trial::open(&path, None)?.run(codex, true)?;
        let state = State::load(&cfg)?;
        assert_eq!(state.bindings.len(), 2);
        for peer in [&a, &b] {
            assert_eq!(
                peer.reply(round)?,
                format!("answer-request-{}-{round}", peer.tag)
            );
            assert_eq!(
                state.bindings[&peer.id()],
                format!("native-{}", peer.account)
            );
            assert_eq!(
                state.cursors[&peer.account],
                format!("cursor-{}-{round}", peer.tag)
            );
            assert_eq!(state.bot_ids[&peer.account], peer.login.ilink_bot_id);
        }
    }
    Ok(())
}

#[test]
fn same_name_and_message_id_keep_each_accounts_attachment_and_reply_context() -> Result<()> {
    let dir = tempdir()?;
    let peer = |tag: &'static str| {
        let (mut file, data) = incoming_file(1, "同名.txt", tag.as_bytes());
        let mut instruction = inbound(2, tag);
        for event in [&mut file, &mut instruction] {
            event["from_user_id"] = json!(format!("peer-{tag}"));
            event["context_token"] = json!(format!("context-{tag}"));
        }
        Peer::with_server(
            tag,
            mock_media(|_| {
                vec![
                    Reply::Json(200, json!({"msgs":[file,instruction]})),
                    data,
                    Reply::Json(200, json!({"upload_param":"ticket"})),
                    Reply::Upload(tag),
                    Reply::Json(200, json!({"ret":0})),
                ]
            }),
        )
    };
    let a = peer("a");
    let b = peer("bb");
    let path = provision(dir.path(), [&a, &b])?;
    let codex = fake_codex(
        r#"
        $jobs = @()
        foreach ($thread in 'first','second') {
            $null = Receive-Rpc thread/start ('"result":{"thread":{"id":"' + $thread + '"}}')
            $turn = Receive-Rpc turn/start '"result":{"turn":{"id":"shared"}}'
            $lines = $turn.input[0].text.Split([char]10)
            $items = ($lines[-1] | ConvertFrom-Json).用户预先发送的资料
            if ($items.Count -ne 1) { throw 'unexpected batch' }
            $jobs += @{thread=$thread; tag=$lines[0]; path=$items[0].路径}
        }
        foreach ($job in $jobs[1],$jobs[0]) {
            if ([IO.File]::ReadAllText($job.path) -ne $job.tag) { throw 'wrong file' }
            Complete-Turn $job.thread shared ('[[FILE:' + $job.path.Replace('\','/') + ']]')
        }
    "#,
    )?;
    Trial::open(&path, None)?.run(codex, true)?;
    for peer in [&a, &b] {
        peer.request("/getupdates")?;
        assert!(peer.calls.recv()?.request.starts_with("GET /c2c/download"));
        let upload = peer.request("/getuploadurl")?;
        assert_eq!(upload["rawsize"], peer.tag.len());
        assert_eq!(upload["to_user_id"], peer.login.ilink_user_id);
        assert!(peer.calls.recv()?.request.starts_with("POST /c2c/upload"));
        let sent = peer.request("/sendmessage")?;
        assert_eq!(
            sent["msg"]["context_token"],
            format!("context-{}", peer.tag)
        );
        assert_eq!(sent["msg"]["to_user_id"], peer.login.ilink_user_id);
        assert_eq!(
            sent["msg"]["item_list"][0]["file_item"]["file_name"],
            "同名.txt"
        );
    }
    Ok(())
}

#[test]
fn rejected_poll_stops_only_that_account_and_does_not_commit_its_cursor() -> Result<()> {
    let dir = tempdir()?;
    let a = Peer::new(
        "a",
        vec![(200, json!({"ret":-14,"get_updates_buf":"rejected"}))],
    );
    let b = Peer::batches("b", 1);
    let path = provision(dir.path(), [&a, &b])?;
    let codex = fake_codex(
        r#"
        $null = Receive-Rpc thread/start '"result":{"thread":{"id":"B"}}'
        $turn = Receive-Rpc turn/start '"result":{"turn":{"id":"one"}}'
        if ($turn.input[0].text -ne 'request-b-1') { throw 'wrong request' }
        Complete-Turn B one healthy
    "#,
    )?;
    let err = Trial::open(&path, None)?.run(codex, true).unwrap_err();
    assert!(err.to_string().contains("getupdates"));
    assert_eq!(a.request("/getupdates")?["get_updates_buf"], "");
    assert_eq!(b.reply(1)?, "healthy");
    let state = State::load(&Config::load(&path)?)?;
    assert!(!state.cursors.contains_key(&a.account));
    assert!(!state.bindings.contains_key(&a.id()));
    assert_eq!(state.cursors[&b.account], "cursor-b-1");
    assert_eq!(state.bindings[&b.id()], "B");
    Ok(())
}

#[test]
fn failed_thread_start_notifies_only_its_owner_while_the_other_turn_completes() -> Result<()> {
    let dir = tempdir()?;
    let a = Peer::batches("a", 1);
    let b = Peer::batches("b", 1);
    let path = provision(dir.path(), [&a, &b])?;
    let codex = fake_codex(&r#"
        foreach ($i in 1..2) {
            $open = [Console]::ReadLine() | ConvertFrom-Json
            if ($open.method -ne 'thread/start') { throw 'expected thread/start' }
            if ([IO.Path]::GetFileName($open.params.cwd) -eq 'ACCOUNT_A') {
                [Console]::WriteLine('{"id":' + $open.id + ',"error":{"code":400,"message":"private-mock-error"}}')
            } else {
                [Console]::WriteLine('{"id":' + $open.id + ',"result":{"thread":{"id":"B"}}}')
                $null = Receive-Rpc turn/start '"result":{"turn":{"id":"one"}}'
            }
        }
        Complete-Turn B one healthy
    "#.replace("ACCOUNT_A", &a.account))?;
    let err = Trial::open(&path, None)?.run(codex, true).unwrap_err();
    assert!(!format!("{err:#}").contains("private-mock-error"));
    let notice = a.reply(1)?;
    assert!(notice.contains("无法启动模型对话") && !notice.contains("private-mock-error"));
    assert_eq!(b.reply(1)?, "healthy");
    let state = State::load(&Config::load(&path)?)?;
    assert!(!state.bindings.contains_key(&a.id()));
    assert_eq!(state.bindings[&b.id()], "B");
    Ok(())
}
