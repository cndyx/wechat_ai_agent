//! Unified backend interface over Codex app-server (stdio JSON-RPC) and OpenCode v2 (HTTP/SSE).
use crate::{
    agents::{AgentEvent, AgentRequest, codex, opencode},
    codex_client::{self, CodexClient, ProbeInfo},
    opencode_client::{self, OpenCodeClient},
    session::SteerResult,
};
use anyhow::{Result, bail};
use serde_json::{Value, json};
use std::{path::Path, time::Duration};

pub enum BackendClient {
    Codex(CodexClient),
    OpenCode(OpenCodeClient),
}

pub enum TurnHandle {
    Codex(codex::Turn),
    OpenCode {
        session_id: String,
        stream: opencode::Stream,
    },
}

impl TurnHandle {
    pub fn session_id(&self) -> &str {
        match self {
            Self::Codex(turn) => &turn.thread_id,
            Self::OpenCode { session_id, .. } => session_id,
        }
    }

    pub fn feed(&mut self, packet: &Value) -> Option<AgentEvent> {
        match self {
            Self::Codex(turn) => turn.event(packet),
            Self::OpenCode { stream, .. } => stream.event(packet),
        }
    }
}

impl BackendClient {
    pub fn connect(
        backend: &str,
        executable: &Path,
        timeout: Duration,
        sandbox_dir: Option<&Path>,
    ) -> Result<Self> {
        match backend {
            "codex" => Ok(Self::Codex(match sandbox_dir {
                Some(dir) => CodexClient::connect_sandboxed(executable, timeout, dir)?,
                None => CodexClient::connect(executable, timeout)?,
            })),
            "opencode" => Ok(Self::OpenCode(OpenCodeClient::connect(
                executable, timeout,
            )?)),
            other => bail!("不支持的模型后端 · {other}"),
        }
    }

    pub fn name(&self) -> &'static str {
        match self {
            Self::Codex(_) => "Codex",
            Self::OpenCode(_) => "OpenCode",
        }
    }

    pub fn open_session(
        &mut self,
        native_id: Option<&str>,
        cwd: &str,
        title: &str,
        model: &str,
        base: &str,
        project_id: &str,
    ) -> Result<String> {
        match self {
            Self::Codex(c) => c.open_thread(native_id, cwd, model, base, project_id),
            Self::OpenCode(c) => c.open_session(native_id, cwd, title, model, base),
        }
    }

    pub fn start_turn(
        &mut self,
        session_id: &str,
        model: &str,
        effort: &str,
        input: &AgentRequest,
    ) -> Result<TurnHandle> {
        match self {
            Self::Codex(c) => Ok(TurnHandle::Codex(
                c.start_turn(session_id, model, effort, input)?,
            )),
            Self::OpenCode(c) => Ok(TurnHandle::OpenCode {
                session_id: session_id.to_owned(),
                stream: c.start_turn(session_id, input)?,
            }),
        }
    }

    pub fn steer(&mut self, handle: &TurnHandle, input: &AgentRequest) -> Result<SteerResult> {
        match (self, handle) {
            (Self::Codex(c), TurnHandle::Codex(t)) => c.steer(t, input),
            (Self::OpenCode(c), TurnHandle::OpenCode { session_id, .. }) => {
                c.steer(session_id, input)
            }
            _ => bail!("后端类型与回合句柄不匹配"),
        }
    }

    pub fn interrupt(&mut self, handle: &TurnHandle) -> Result<()> {
        match (self, handle) {
            (Self::Codex(c), TurnHandle::Codex(t)) => c.interrupt(t),
            (Self::OpenCode(c), TurnHandle::OpenCode { session_id, .. }) => {
                c.interrupt(session_id)
            }
            _ => bail!("后端类型与回合句柄不匹配"),
        }
    }

    pub fn archive(&mut self, session_id: &str) -> Result<()> {
        match self {
            Self::Codex(c) => c.archive(session_id),
            Self::OpenCode(c) => c.archive(session_id),
        }
    }

    pub fn read_event(&mut self, timeout: Duration) -> Result<Option<Value>> {
        match self {
            Self::Codex(c) => {
                let Some(packet) = c.read_event(timeout)? else {
                    return Ok(None);
                };
                if let Some(req_id) = packet.get("id")
                    && packet.get("method").is_some()
                {
                    let _ = c.send(&json!({
                        "id": req_id,
                        "error": {"code": -32601, "message": "Unsupported server request"}
                    }));
                    return Ok(None);
                }
                Ok(Some(packet))
            }
            Self::OpenCode(c) => c.read_event(timeout),
        }
    }
}

pub fn probe(backend: &str, executable: &Path, timeout: Duration) -> Result<ProbeInfo> {
    match backend {
        "codex" => codex_client::probe_info(executable, timeout),
        "opencode" => Ok(ProbeInfo {
            models: opencode_client::probe(executable, timeout)?,
            model_efforts: Default::default(),
            rate_limits: None,
        }),
        other => bail!("不支持的模型后端 · {other}"),
    }
}
