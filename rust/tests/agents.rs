use bridge::agents::{AgentEvent, AgentRequest, codex, opencode};
use bridge::session::SteerResult;
use serde_json::{Value, json};

#[test]
fn codex_creates_with_project_and_resumes_without_duplicating_history() {
    let start = codex::thread_start(1, "C:/work", "codex-test", "角色", "project");
    assert_eq!(
        start,
        json!({
            "id":1,"method":"thread/start",
            "params":{"baseInstructions":"角色","approvalPolicy":"never","cwd":"C:/work",
                "model":"codex-test","projectId":"project"}
        })
    );
    assert_eq!(
        codex::thread_resume(2, "t", "C:/work", "", ""),
        json!({
            "id":2,"method":"thread/resume",
            "params":{"approvalPolicy":"never","cwd":"C:/work","threadId":"t","excludeTurns":true}
        })
    );
    let result = json!({"id":1,"result":{"thread":{"id":"t"}}});
    assert_eq!(codex::rpc_result(1, &result).unwrap()["thread"]["id"], "t");
    assert!(codex::rpc_result(2, &result).is_err());
    let error = json!({"id":2,"error":{"code":-32600,"message":"thread archived"}});
    assert!(
        codex::rpc_result(2, &error)
            .unwrap_err()
            .to_string()
            .contains("thread archived")
    );
}

#[test]
fn codex_start_and_steer_keep_rendered_image_order_and_target_the_exact_turn() {
    let input = AgentRequest {
        prompt: "核对 [图片1] 与 [图片2]".into(),
        images: vec![r"C:\图\B.png".into(), r"C:\图\A.png".into()],
    };
    let items = json!([
        {"type":"text","text":"核对 [图片1] 与 [图片2]"},
        {"type":"localImage","path":r"C:\图\B.png"},
        {"type":"localImage","path":r"C:\图\A.png"},
    ]);
    assert_eq!(
        codex::turn_start(3, "thread", "demo", "medium", &input),
        json!({
            "id":3,"method":"turn/start",
            "params":{"threadId":"thread","input":items,"model":"demo","effort":"medium"}
        })
    );
    assert_eq!(
        codex::turn_start(3, "thread", "", "", &input),
        json!({
            "id":3,"method":"turn/start",
            "params":{"threadId":"thread","input":items}
        })
    );
    assert_eq!(
        codex::turn_steer(4, "thread", "turn", &input),
        json!({
            "id":4,"method":"turn/steer",
            "params":{"threadId":"thread","input":items,"expectedTurnId":"turn"}
        })
    );
    assert_eq!(
        codex::turn_interrupt(5, "thread", "turn"),
        json!({
            "id":5,"method":"turn/interrupt","params":{"threadId":"thread","turnId":"turn"}
        })
    );
}

#[test]
fn only_explicit_no_active_turn_can_start_another_run() {
    let steer = |v: Value| codex::steer_result(4, "turn", &v);
    let error = |id, message| json!({"id":id,"error":{"code":-32600,"message":message}});
    assert_eq!(
        steer(json!({"id":4,"result":{"turnId":"turn"}})),
        SteerResult::Accepted
    );
    assert_eq!(
        steer(error(4, "No active turn to steer")),
        SteerResult::Declined
    );
    assert_eq!(
        steer(error(3, "No active turn to steer")),
        SteerResult::Unknown
    );
    assert_eq!(
        steer(error(4, "expected turn does not match")),
        SteerResult::Unknown
    );
    assert_eq!(
        steer(json!({"id":4,"result":{"turnId":"other"}})),
        SteerResult::Unknown
    );
}

fn message(phase: &str, text: &str) -> Value {
    json!({"method":"item/completed","params":{
        "threadId":"T","turnId":"R",
        "item":{"type":"agentMessage","phase":phase,"text":text}
    }})
}

fn completed(status: &str) -> Value {
    json!({"method":"turn/completed","params":{
        "threadId":"T","turn":{"id":"R","status":status}
    }})
}

#[test]
fn codex_stream_routes_only_the_matching_turn_and_separates_progress_from_final() {
    let mut run = codex::Turn::new("T", "R");
    let mut delta = json!({"method":"item/agentMessage/delta","params":{
        "threadId":"T","turnId":"R","itemId":"1","delta":"片段"
    }});
    assert_eq!(run.event(&delta), Some(AgentEvent::Delta("片段".into())));
    delta["params"]["threadId"] = "other".into();
    assert_eq!(run.event(&delta), None);
    let mut wrong = completed("completed");
    wrong["params"]["turn"]["id"] = "other".into();
    assert_eq!(run.event(&wrong), None);
    assert_eq!(
        run.event(&message("commentary", "进展")),
        Some(AgentEvent::Progress("进展".into()))
    );
    assert_eq!(run.event(&message("partial_answer", "未完成")), None);
    assert_eq!(run.event(&message("final_answer", "已完成")), None);
    let mut fallback = message("", "早期格式的正文");
    fallback["params"]["item"]["phase"] = Value::Null;
    assert_eq!(run.event(&fallback), None);
    assert_eq!(
        run.event(&completed("completed")),
        Some(AgentEvent::Completed("已完成".into()))
    );
    assert_eq!(run.event(&completed("completed")), None);
}

#[test]
fn codex_final_can_be_unphased_but_never_commentary() {
    let mut run = codex::Turn::new("T", "R");
    let mut item = message("", "未标注阶段");
    item["params"]["item"]
        .as_object_mut()
        .unwrap()
        .remove("phase");
    run.event(&item);
    run.event(&message("commentary", "进展"));
    assert_eq!(
        run.event(&completed("completed")),
        Some(AgentEvent::Completed("未标注阶段".into()))
    );
    let mut run = codex::Turn::new("T", "R");
    run.event(&message("commentary", "进展"));
    assert_eq!(
        run.event(&completed("completed")),
        Some(AgentEvent::Completed(String::new()))
    );
}

#[test]
fn codex_distinguishes_retrying_error_failure_and_interruption() {
    let mut run = codex::Turn::new("T", "R");
    let mut error = json!({"method":"error", "params":{
        "threadId":"T","turnId":"R","error":{"message":"offline"},"willRetry":true
    }});
    assert_eq!(run.event(&error), None);
    error["params"]["willRetry"] = false.into();
    assert_eq!(
        run.event(&error),
        Some(AgentEvent::Failed("offline".into()))
    );
    assert_eq!(run.event(&completed("failed")), None);
    let mut failed = completed("failed");
    failed["params"]["turn"]["error"] = json!({"message":"model not found"});
    assert_eq!(
        codex::Turn::new("T", "R").event(&failed),
        Some(AgentEvent::Failed("model not found".into()))
    );
    assert_eq!(
        codex::Turn::new("T", "R").event(&completed("interrupted")),
        Some(AgentEvent::Interrupted)
    );
}

#[test]
fn opencode_v2_payload_names_model_and_encodes_local_files() {
    assert_eq!(
        opencode::create_session("C:/work", "样例", "test/model#high"),
        json!({
            "location":{"directory":"C:/work"},"title":"样例",
            "model":{"providerID":"test","id":"model","variant":"high"}
        })
    );
    let request = AgentRequest {
        prompt: "核对".into(),
        images: vec!["图 #1%.png".into()],
    };
    let body = opencode::prompt(&request, false).unwrap();
    assert!(body.get("delivery").is_none());
    assert_eq!(body["text"], "核对");
    assert_eq!(body["files"][0]["name"], "图 #1%.png");
    let uri = body["files"][0]["uri"].as_str().unwrap();
    assert!(uri.starts_with("file:///"));
    assert!(uri.ends_with("/%E5%9B%BE%20%231%25.png"));
    assert_eq!(
        opencode::prompt(&request, true).unwrap()["delivery"],
        "steer"
    );
}

#[cfg(windows)]
#[test]
fn opencode_uses_windows_file_uri_for_drive_paths_and_shares() {
    let request = AgentRequest {
        prompt: "".into(),
        images: vec![r"C:\DX\image.png".into(), r"\\host\folder\image.png".into()],
    };
    let body = opencode::prompt(&request, false).unwrap();
    assert_eq!(body["files"][0]["uri"], "file:///C:/DX/image.png");
    assert_eq!(body["files"][1]["uri"], "file://host/folder/image.png");
}

#[test]
fn opencode_stream_drops_prior_text_on_new_input_and_isolates_other_sessions() {
    let mut run = opencode::Stream::new("S");
    assert_eq!(run.line(": heartbeat").unwrap(), None);
    assert!(run.line("data: {").is_err());
    assert_eq!(
        run.line(r#"data: {"type":"session.text.delta","data":{"sessionID":"S","delta":"检查"}}"#)
            .unwrap(),
        Some(AgentEvent::Delta("检查".into()))
    );
    let mut push = |kind: &str, text: &str| {
        run.event(&json!({
            "type":format!("session.{kind}"),"data":{"sessionID":"S","text":text}
        }))
    };
    push("tool.called", "");
    push("text.ended", "进度");
    assert_eq!(
        push("step.streamed", ""),
        Some(AgentEvent::Progress("进度".into()))
    );
    push("text.ended", "之前的回复");
    push("inbox.delivered", "");
    push("text.ended", "第一行");
    push("text.ended", "第二行");
    assert_eq!(
        run.event(&json!({"type":"session.execution.succeeded","data":{"sessionID":"other"}})),
        None
    );
    assert_eq!(
        run.event(&json!({"type":"session.execution.succeeded","data":{"sessionID":"S"}})),
        Some(AgentEvent::Completed("第一行\n第二行".into()))
    );
}

#[test]
fn opencode_failure_and_interruption_are_terminal() {
    let mut stream = opencode::Stream::new("S");
    let failure =
        json!({"type":"session.execution.failed","data":{"sessionID":"S","error":{"type":"busy"}}});
    let interrupt = json!({"type":"session.execution.interrupted","data":{"sessionID":"S"}});
    assert_eq!(
        stream.event(&failure),
        Some(AgentEvent::Failed("busy".into()))
    );
    assert_eq!(stream.event(&interrupt), None);
    assert_eq!(
        opencode::Stream::new("S").event(&interrupt),
        Some(AgentEvent::Interrupted)
    );
}
