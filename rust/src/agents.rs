//! Protocol adapters. The transport owns the subprocess or HTTP connection.
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct AgentRequest {
    pub prompt: String,
    pub images: Vec<String>,
}

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub enum AgentEvent {
    Delta(String),
    Progress(String),
    Completed(String),
    Failed(String),
    Interrupted,
}

/// Codex app-server JSON-RPC. Request IDs are transport-local, independent
/// from Bridge run IDs and the server's thread and turn IDs.
pub mod codex {
    use super::*;
    use crate::session::SteerResult;
    use anyhow::{Context, Result, bail, ensure};

    fn rpc(id: u64, method: &str, params: Value) -> Value {
        json!({"id":id,"method":method,"params":params})
    }

    pub fn initialize(id: u64) -> Value {
        rpc(
            id,
            "initialize",
            json!({
                "clientInfo":{"name":"bridge","title":"Agent Bridge","version":env!("CARGO_PKG_VERSION")},
                "capabilities":{"experimentalApi":true}
            }),
        )
    }

    pub fn initialized() -> Value {
        json!({"method":"initialized"})
    }

    fn thread_params(cwd: &str, model: &str, base: &str) -> Value {
        // Let the selected CLI configuration supply the sandbox policy.
        let mut params = json!({"cwd":cwd,"approvalPolicy":"never"});
        if !model.is_empty() {
            params["model"] = model.into();
        }
        if !base.is_empty() {
            params["baseInstructions"] = base.into();
        }
        params
    }

    pub fn thread_start(id: u64, cwd: &str, model: &str, base: &str, project_id: &str) -> Value {
        let mut params = thread_params(cwd, model, base);
        if !project_id.is_empty() {
            params["projectId"] = project_id.into();
        }
        rpc(id, "thread/start", params)
    }

    pub fn thread_resume(id: u64, native_id: &str, cwd: &str, model: &str, base: &str) -> Value {
        let mut params = thread_params(cwd, model, base);
        params["threadId"] = native_id.into();
        params["excludeTurns"] = true.into();
        rpc(id, "thread/resume", params)
    }

    pub fn thread_archive(id: u64, native_id: &str) -> Value {
        rpc(id, "thread/archive", json!({"threadId": native_id}))
    }

    fn input(request: &AgentRequest) -> Vec<Value> {
        let mut items = vec![json!({"type":"text", "text":request.prompt})];
        items.extend(
            request
                .images
                .iter()
                .map(|path| json!({"type":"localImage", "path":path})),
        );
        items
    }

    pub fn turn_start(
        id: u64,
        native_id: &str,
        model: &str,
        effort: &str,
        request: &AgentRequest,
    ) -> Value {
        let mut params = json!({"threadId":native_id,"input":input(request)});
        if !model.is_empty() {
            params["model"] = model.into();
        }
        if !effort.is_empty() {
            params["effort"] = effort.into();
        }
        rpc(id, "turn/start", params)
    }

    pub fn turn_steer(id: u64, native_id: &str, turn_id: &str, request: &AgentRequest) -> Value {
        rpc(
            id,
            "turn/steer",
            json!({
                "threadId":native_id, "expectedTurnId":turn_id, "input":input(request)
            }),
        )
    }

    pub fn turn_interrupt(id: u64, native_id: &str, turn_id: &str) -> Value {
        rpc(
            id,
            "turn/interrupt",
            json!({"threadId":native_id,"turnId":turn_id}),
        )
    }

    pub fn rpc_result(id: u64, message: &Value) -> Result<&Value> {
        ensure!(message["id"] == id, "Codex response ID mismatch");
        if let Some(error) = message.get("error") {
            bail!(
                "Codex {}: {}",
                error["code"],
                error["message"].as_str().unwrap_or("RPC error")
            );
        }
        message
            .get("result")
            .context("Codex response missing result")
    }

    pub fn steer_result(id: u64, turn_id: &str, message: &Value) -> SteerResult {
        if message["id"] == id
            && message["error"]["code"] == -32600
            && message["error"]["message"]
                .as_str()
                .is_some_and(|s| s.to_ascii_lowercase().contains("no active turn"))
        {
            return SteerResult::Declined;
        }
        if rpc_result(id, message).is_ok_and(|result| result["turnId"] == turn_id) {
            SteerResult::Accepted
        } else {
            SteerResult::Unknown
        }
    }

    /// Collect a single turn. Only completed agent messages are authoritative;
    /// transient deltas and commentary must not be echoed as final answers.
    pub struct Turn {
        pub(crate) thread_id: String,
        pub(crate) turn_id: String,
        final_text: Option<String>,
        unphased: Option<String>,
        done: bool,
    }

    impl Turn {
        pub fn new(thread_id: &str, turn_id: &str) -> Self {
            Self {
                thread_id: thread_id.into(),
                turn_id: turn_id.into(),
                final_text: None,
                unphased: None,
                done: false,
            }
        }

        pub fn event(&mut self, notification: &Value) -> Option<AgentEvent> {
            let params = &notification["params"];
            if self.done || params["threadId"] != self.thread_id {
                return None;
            }
            let method = notification["method"].as_str()?;
            if method == "turn/completed" {
                let turn = &params["turn"];
                if turn["id"] != self.turn_id {
                    return None;
                }
                self.done = true;
                return Some(match turn["status"].as_str() {
                    Some("completed") => AgentEvent::Completed(
                        self.final_text
                            .take()
                            .or(self.unphased.take())
                            .unwrap_or_default(),
                    ),
                    Some("interrupted") => AgentEvent::Interrupted,
                    _ => AgentEvent::Failed(
                        turn["error"]["message"]
                            .as_str()
                            .unwrap_or("Codex turn failed")
                            .into(),
                    ),
                });
            }
            if params["turnId"] != self.turn_id {
                return None;
            }
            match method {
                "item/agentMessage/delta" => {
                    Some(AgentEvent::Delta(params["delta"].as_str()?.into()))
                }
                "item/completed" if params["item"]["type"] == "agentMessage" => {
                    let item = &params["item"];
                    let text = item["text"].as_str()?.to_owned();
                    match item["phase"].as_str() {
                        Some("commentary") => return Some(AgentEvent::Progress(text)),
                        Some("final_answer") => self.final_text = Some(text),
                        None => self.unphased = Some(text),
                        _ => {}
                    }
                    None
                }
                "error" if params["willRetry"] == false => {
                    self.done = true;
                    Some(AgentEvent::Failed(
                        params["error"]["message"].as_str()?.into(),
                    ))
                }
                _ => None,
            }
        }
    }
}

/// OpenCode v2 HTTP payloads and session-scoped event stream.
pub mod opencode {
    use super::*;
    use anyhow::{Context, Result};
    use std::fmt::Write;

    pub fn create_session(directory: &str, title: &str, model: &str) -> Value {
        let title = if title.is_empty() { "Bridge" } else { title };
        let mut body = json!({"location":{"directory":directory},"title":title});
        if let Some((provider, name)) = model.split_once('/') {
            let (name, variant) = name.split_once('#').unwrap_or((name, ""));
            body["model"] = json!({"providerID":provider,"id":name});
            if !variant.is_empty() {
                body["model"]["variant"] = variant.into();
            }
        }
        body
    }

    // Match Path.as_uri(), including the drive colon and UTF-8 filename bytes.
    fn image_file(path: &str) -> Result<Value> {
        let path = std::path::absolute(path)?;
        let name = path
            .file_name()
            .context("Image path missing filename")?
            .to_string_lossy();
        let path = path.to_string_lossy().replace('\\', "/");
        let mut uri = String::from("file:");
        let tail = if path.starts_with("//") {
            &path[..]
        } else if path.as_bytes().get(1) == Some(&b':') {
            uri.push_str("///");
            uri.push_str(&path[..2]);
            &path[2..]
        } else {
            uri.push_str("//");
            &path[..]
        };
        for byte in tail.bytes() {
            if byte.is_ascii_alphanumeric() || b"/-_.~".contains(&byte) {
                uri.push(char::from(byte));
            } else {
                write!(uri, "%{byte:02X}")?;
            }
        }
        Ok(json!({"uri":uri,"name":name}))
    }

    pub fn prompt(request: &AgentRequest, steer: bool) -> Result<Value> {
        let files = request
            .images
            .iter()
            .map(|p| image_file(p))
            .collect::<Result<Vec<_>>>()?;
        let mut body = json!({"text":request.prompt,"files":files});
        if steer {
            body["delivery"] = "steer".into();
        }
        Ok(body)
    }

    pub struct Stream {
        session_id: String,
        texts: Vec<String>,
        using_tools: bool,
        done: bool,
    }

    impl Stream {
        pub fn new(session_id: &str) -> Self {
            Self {
                session_id: session_id.into(),
                texts: Vec::new(),
                using_tools: false,
                done: false,
            }
        }

        /// A line from GET /api/event, subscribed before posting the prompt.
        pub fn line(&mut self, line: &str) -> Result<Option<AgentEvent>> {
            let Some(data) = line.strip_prefix("data:") else {
                return Ok(None);
            };
            let message = serde_json::from_str(data)?;
            Ok(self.event(&message))
        }

        pub fn event(&mut self, message: &Value) -> Option<AgentEvent> {
            let data = &message["data"];
            if self.done || data["sessionID"] != self.session_id {
                return None;
            }
            match message["type"].as_str()? {
                "session.inbox.delivered" => {
                    self.texts.clear();
                    self.using_tools = false;
                }
                "session.text.delta" => {
                    return Some(AgentEvent::Delta(data["delta"].as_str()?.into()));
                }
                "session.text.ended" => self.texts.push(data["text"].as_str()?.into()),
                "session.tool.called" => self.using_tools = true,
                "session.step.streamed" if self.using_tools => {
                    self.using_tools = false;
                    if !self.texts.is_empty() {
                        return Some(AgentEvent::Progress(
                            std::mem::take(&mut self.texts).join("\n"),
                        ));
                    }
                }
                "session.execution.succeeded" => {
                    self.done = true;
                    return Some(AgentEvent::Completed(self.texts.join("\n")));
                }
                "session.execution.failed" => {
                    self.done = true;
                    let error = &data["error"];
                    return Some(AgentEvent::Failed(
                        error["message"]
                            .as_str()
                            .or_else(|| error["type"].as_str())
                            .unwrap_or("OpenCode execution failed")
                            .into(),
                    ));
                }
                "session.execution.interrupted" => {
                    self.done = true;
                    return Some(AgentEvent::Interrupted);
                }
                _ => {}
            }
            None
        }
    }
}
