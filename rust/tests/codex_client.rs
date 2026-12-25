#![cfg(windows)]

use bridge::codex_client::CodexClient;
use serde_json::json;
use std::process::Command;
use std::time::{Duration, Instant};

// Only the stdio contract is exercised. No installed or signed-in CLI is needed.
fn mock(script: &str) -> Command {
    let harness = r#"
        $ErrorActionPreference = 'Stop'
        [Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        function Receive-Method($method) {
            $msg = [Console]::ReadLine() | ConvertFrom-Json
            if ($msg.method -ne $method) { throw "Expected $method" }
            $msg
        }
        $first = Receive-Method initialize
        if ($first.id -ne 1) { throw 'Bad id' }
        [Console]::WriteLine('{"id":1,"result":{"userAgent":"mock"}}')
        $null = Receive-Method initialized
    "#;
    let mut cmd = Command::new("powershell.exe");
    cmd.args([
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        &format!("{harness}\n{script}"),
    ]);
    cmd
}

#[test]
fn model_probe_preserves_interleaved_notifications_and_reads_all_pages() {
    let command = mock(
        r#"
        $query = Receive-Method model/list
        if ($query.params.includeHidden -ne $false) { throw 'Wrong options' }
        [Console]::WriteLine('{"method":"mock/early","params":{"text":"第一条"}}')
        [Console]::WriteLine('{"id":2,"result":{"data":[{"id":"m1"}],"nextCursor":"more"}}')
        $query = Receive-Method model/list
        if ($query.params.cursor -ne 'more') { throw 'No cursor' }
        [Console]::WriteLine('{"method":"mock/second","params":{}}')
        [Console]::WriteLine('{"id":3,"result":{"data":[{"id":"m2"}],"nextCursor":null}}')
        $null = [Console]::ReadLine()
    "#,
    );
    let mut client = CodexClient::spawn(command, Duration::from_secs(8)).unwrap();
    assert_eq!(client.models().unwrap(), ["m1", "m2"]);
    let first = client.read_event(Duration::ZERO).unwrap().unwrap();
    assert_eq!(first["params"]["text"], "第一条");
    let second = client.read_event(Duration::ZERO).unwrap().unwrap();
    assert_eq!(second["method"], "mock/second");
    assert_eq!(client.read_event(Duration::from_millis(10)).unwrap(), None);
}

#[test]
fn rpc_errors_stay_correlated_and_the_next_notification_is_readable() {
    let command = mock(
        r#"
        $null = Receive-Method model/list
        [Console]::WriteLine('{"id":2,"error":{"code":-32600,"message":"mock failure"}}')
        $null = Receive-Method ping
        [Console]::WriteLine('{"method":"pong"}')
    "#,
    );
    let mut client = CodexClient::spawn(command, Duration::from_secs(8)).unwrap();
    let error = client.models().unwrap_err().to_string();
    assert!(error.contains("-32600") && error.contains("mock failure"));
    client.send(&json!({"method":"ping"})).unwrap();
    assert_eq!(
        client.read_event(Duration::from_secs(2)).unwrap(),
        Some(json!({"method":"pong"}))
    );
}

#[test]
fn stalled_rpc_terminates_the_owned_child() {
    let command = mock(
        r#"
        $null = Receive-Method model/list
        Start-Sleep -Seconds 30
    "#,
    );
    let mut client = CodexClient::spawn(command, Duration::from_secs(3)).unwrap();
    let started = Instant::now();
    assert!(client.models().unwrap_err().to_string().contains("超时"));
    assert!(started.elapsed() < Duration::from_secs(10));
    assert_closed(&mut client);
}

fn assert_closed(client: &mut CodexClient) {
    // A quiet pipe returns Ok(None). A terminated worker closes its stdout.
    let err = client.read_event(Duration::from_secs(1)).unwrap_err();
    assert!(err.to_string().contains("输出管道已关闭"));
}

#[test]
fn relay_through_a_mock_turn_preserves_native_images_and_copied_thread() -> anyhow::Result<()> {
    use bridge::{
        agents::AgentEvent,
        channels::{self, Media},
        config::Config,
        message::{Message, MessageItem},
        service::{Effect, Service},
        state::State,
    };
    let command = mock(
        r#"
        $thread = Receive-Method thread/start
        if (!$thread.params.baseInstructions.Contains('只处理明确的请求') -or
            $thread.params.baseInstructions.Contains('核对照片') -or
            $thread.params.projectId -ne 'demo-project') { throw 'Bad thread instructions' }
        [Console]::WriteLine('{"id":2,"result":{"thread":{"id":"native-A"}}}')
        $start = Receive-Method turn/start
        $items = $start.params.input
        if ($start.params.threadId -ne 'native-A' -or $items.Count -ne 2 -or
            !$items[0].text.Contains('核对照片') -or $items[0].text.Contains('只处理明确的请求') -or
            $items[1].type -ne 'localImage' -or $items[1].path -ne 'C:/demo/图.jpg') { throw 'Bad input' }
        [Console]::WriteLine('{"method":"item/completed","params":{"threadId":"native-A","turnId":"turn1","item":{"type":"agentMessage","phase":"commentary","text":"正在核对"}}}')
        [Console]::WriteLine('{"id":3,"result":{"turn":{"id":"turn1"}}}')
        $more = Receive-Method turn/steer
        if ($more.params.expectedTurnId -ne 'turn1' -or $more.params.input[0].text -ne '抄送乙') { throw 'Bad steer' }
        [Console]::WriteLine('{"id":4,"result":{"turnId":"turn1"}}')
        [Console]::WriteLine('{"method":"item/completed","params":{"threadId":"native-A","turnId":"turn1","item":{"type":"agentMessage","phase":"final_answer","text":"完成。<bridge:cc to=\"乙\">照片已核对。</bridge:cc>"}}}')
        [Console]::WriteLine('{"method":"turn/completed","params":{"threadId":"native-A","turn":{"id":"turn1","status":"completed"}}}')
    "#,
    );
    let mut client = CodexClient::spawn(command, Duration::from_secs(8))?;
    let mut svc = Service::new(Config::load("tests/fixtures/demo.yaml")?, State::default())?;
    let id = "ilink:demo:peer";
    let mut materials = Message::text("m", "wxid_fixture_peer", "wxid_fixture_peer", "");
    materials.items = vec![MessageItem::Image {
        path: "C:/demo/图.jpg".into(),
        quality: String::new(),
    }];
    assert!(svc.ingest(materials, 1)?.is_empty());
    let message = channels::ilink(
        "demo",
        "bot",
        &json!({
            "from_user_id":"peer", "message_id":2,
            "item_list":[{"type":1,"text_item":{"text":"核对照片"}}]
        }),
        &json!({}),
        &Media::new(),
    )?;
    let start = svc.ingest(message, 2)?;
    let Effect::Start { run, input } = &start[0] else {
        panic!()
    };
    let base = bridge::prompt::build_base_instructions(&svc.config, id, &svc.templates)?;
    let native = client.open_thread(None, "C:/demo", "demo", &base, "demo-project")?;
    let mut turn = client.start_turn(&native, "demo", "medium", input)?;
    let early = client.read_event(Duration::ZERO)?.unwrap();
    let Some(AgentEvent::Progress(text)) = turn.event(&early) else {
        panic!()
    };
    let progress = svc.progress(id, run.id, &text)?;
    assert!(
        matches!(&progress[0], Effect::Notice{target,content} if target==id && content.contains("正在核对"))
    );
    let more = svc.ingest(Message::text("3", id, "peer", "抄送乙"), 3)?;
    let Effect::Steer { input, .. } = &more[0] else {
        panic!()
    };
    let status = client.steer(&turn, input)?;
    assert!(svc.steered(id, run.id, status)?.is_empty());
    let mut next = || client.read_event(Duration::from_secs(3)).unwrap().unwrap();
    assert!(turn.event(&next()).is_none());
    let Some(AgentEvent::Completed(answer)) = turn.event(&next()) else {
        panic!()
    };
    let result = svc.complete(id, run.id, &native, &answer)?;
    let [Effect::Deliver { plan }] = result.as_slice() else {
        panic!()
    };
    assert_eq!(plan.deliveries.len(), 2);
    assert_eq!(plan.deliveries[0].content, "完成。");
    assert_eq!(plan.deliveries[1].target, "ilink:other:peer");
    assert_eq!(
        plan.deliveries[1].source_session_id.as_deref(),
        Some("native-A")
    );
    assert_eq!(svc.state.bindings[id], "native-A");
    Ok(())
}

#[test]
fn resumed_turn_can_be_interrupted_and_archived() -> anyhow::Result<()> {
    let command = mock(
        r#"
        $resume = Receive-Method thread/resume
        if ($resume.params.threadId -ne 'old') { throw 'Wrong thread' }
        [Console]::WriteLine('{"id":2,"result":{"thread":{"id":"old"}}}')
        $null = Receive-Method turn/start
        [Console]::WriteLine('{"id":3,"result":{"turn":{"id":"new"}}}')
        $stop = Receive-Method turn/interrupt
        if ($stop.params.turnId -ne 'new') { throw 'Wrong turn' }
        [Console]::WriteLine('{"id":4,"result":{}}')
        $archive = Receive-Method thread/archive
        if ($archive.params.threadId -ne 'old') { throw 'Wrong archive' }
        [Console]::WriteLine('{"id":5,"result":{}}')
    "#,
    );
    let mut client = CodexClient::spawn(command, Duration::from_secs(8))?;
    let thread = client.open_thread(Some("old"), "C:/demo", "", "", "")?;
    let turn = client.start_turn(&thread, "", "", &Default::default())?;
    client.interrupt(&turn)?;
    client.archive(&thread)
}

#[test]
fn rate_limits_reads_primary_and_secondary_windows() -> anyhow::Result<()> {
    let command = mock(
        r#"
        $req = Receive-Method account/rateLimits/read
        [Console]::WriteLine('{"id":2,"result":{"rateLimits":{"primary":{"usedPercent":12,"windowDurationMins":300,"resetsAt":1788800000},"secondary":{"usedPercent":35,"windowDurationMins":10080}}}}')
    "#,
    );
    let mut client = CodexClient::spawn(command, Duration::from_secs(8))?;
    let limits = client.rate_limits().expect("rate limits");
    let primary = limits.primary.unwrap();
    assert_eq!(primary.used_percent, 12.0);
    assert_eq!(primary.window_duration_mins, 300);
    assert_eq!(primary.resets_at, Some(1788800000));
    let secondary = limits.secondary.unwrap();
    assert_eq!(secondary.used_percent, 35.0);
    assert_eq!(secondary.window_duration_mins, 10080);
    Ok(())
}

#[test]
fn blocked_stdin_also_has_a_deadline_and_no_visible_child_window() {
    let command = mock(
        r#"
        $window = [Diagnostics.Process]::GetCurrentProcess().MainWindowHandle.ToInt64()
        [Console]::WriteLine('{"method":"mock/window","handle":' + $window + '}')
        Start-Sleep -Seconds 30
    "#,
    );
    let mut client = CodexClient::spawn(command, Duration::from_secs(3)).unwrap();
    let check = client.read_event(Duration::from_secs(2)).unwrap().unwrap();
    assert_eq!(check["handle"], 0);
    let large = json!({"method":"mock/write","params":{"data":"a".repeat(2_000_000)}});
    let started = Instant::now();
    assert!(
        client
            .send(&large)
            .unwrap_err()
            .to_string()
            .contains("超时")
    );
    assert!(started.elapsed() < Duration::from_secs(10));
    assert_closed(&mut client);
}
