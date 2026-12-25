//! One owned Codex app-server child. Calling the probe never creates a thread or turn.
use crate::agents::{AgentRequest, codex};
use crate::session::SteerResult;
use anyhow::{Context, Result, bail};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, VecDeque};
use std::io::{self, BufRead, BufReader, Write};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::time::{Duration, Instant};

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct RateLimitWindow {
    #[serde(default, alias = "usedPercent")]
    pub used_percent: f64,
    #[serde(default, alias = "windowDurationMins")]
    pub window_duration_mins: u64,
    #[serde(default, alias = "resetsAt")]
    pub resets_at: Option<i64>,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct RateLimits {
    #[serde(default)]
    pub primary: Option<RateLimitWindow>,
    #[serde(default)]
    pub secondary: Option<RateLimitWindow>,
}

pub type ModelEfforts = BTreeMap<String, Vec<String>>;

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct ProbeInfo {
    #[serde(default)]
    pub models: Vec<String>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub model_efforts: ModelEfforts,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rate_limits: Option<RateLimits>,
}

pub struct CodexClient {
    child: Child,
    last_id: u64,
    outgoing: Sender<Vec<u8>>,
    written: Receiver<io::Result<()>>,
    incoming: Receiver<Result<Value>>,
    pending: VecDeque<Value>,
    timeout: Duration,
}

impl CodexClient {
    pub fn connect(executable: &Path, timeout: Duration) -> Result<Self> {
        Self::spawn(Self::app_server(executable, None), timeout)
    }

    pub fn connect_sandboxed(executable: &Path, timeout: Duration, cwd: &Path) -> Result<Self> {
        Self::spawn(Self::app_server(executable, Some(cwd)), timeout)
    }

    fn app_server(executable: &Path, sandbox_dir: Option<&Path>) -> Command {
        let mut command = Command::new(executable);
        if let Some(dir) = sandbox_dir {
            command
                .current_dir(dir)
                .args(["--config", r#"sandbox_mode="workspace-write""#]);
        }
        command.args([
            "--config",
            "memories.use_memories=false",
            "--config",
            "memories.generate_memories=false",
            "app-server",
            "--listen",
            "stdio://",
        ]);
        command
    }

    /// Start a new process and complete the app-server handshake.
    pub fn spawn(mut command: Command, timeout: Duration) -> Result<Self> {
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .context("启动 Codex app-server 失败")?;
        let mut stdin = child.stdin.take().unwrap();
        let stdout = child.stdout.take().unwrap();
        let (outgoing, send) = mpsc::channel::<Vec<u8>>();
        let (ack, written) = mpsc::channel();
        let (tx, incoming) = mpsc::channel();
        // A large prompt can fill the pipe if the child has stopped reading.
        // Keep both blocking pipe operations off the thread enforcing deadlines.
        std::thread::spawn(move || {
            for bytes in send {
                let result = stdin.write_all(&bytes).and_then(|_| stdin.flush());
                if ack.send(result).is_err() {
                    break;
                }
            }
        });
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines() {
                let packet = line.context("读取 Codex 输出失败").and_then(|line| {
                    serde_json::from_str(&line).context("Codex 输出不是有效的 JSON")
                });
                if tx.send(packet).is_err() {
                    break;
                }
            }
        });
        let mut client = Self {
            child,
            last_id: 1,
            outgoing,
            written,
            incoming,
            pending: VecDeque::new(),
            timeout,
        };
        let init = client.request(&codex::initialize(1))?;
        codex::rpc_result(1, &init)?;
        client.send(&codex::initialized())?;
        Ok(client)
    }

    pub fn send(&mut self, packet: &Value) -> Result<()> {
        let mut bytes = serde_json::to_vec(packet)?;
        bytes.push(b'\n');
        self.outgoing
            .send(bytes)
            .map_err(|_| anyhow::anyhow!("Codex 输入管道已关闭"))?;
        match self.written.recv_timeout(self.timeout) {
            Ok(result) => result.context("写入 Codex 输入失败"),
            Err(_) => {
                self.stop();
                bail!("等待 Codex 写入超时或管道已关闭")
            }
        }
    }

    fn receive(&self, timeout: Duration) -> Result<Option<Value>> {
        match self.incoming.recv_timeout(timeout) {
            Ok(packet) => packet.map(Some),
            Err(RecvTimeoutError::Timeout) => Ok(None),
            Err(RecvTimeoutError::Disconnected) => bail!("Codex 输出管道已关闭"),
        }
    }

    /// One outstanding RPC at a time. A turn can start streaming before its
    /// acknowledgement arrives; preserve these packets in their original order.
    pub fn request(&mut self, packet: &Value) -> Result<Value> {
        let id = packet.get("id").context("Codex 请求缺少 ID")?;
        self.send(packet)?;
        let started = Instant::now();
        while started.elapsed() < self.timeout {
            let remaining = self.timeout.saturating_sub(started.elapsed());
            let Some(response) = self.receive(remaining)? else {
                break;
            };
            if response.get("id") == Some(id) && response.get("method").is_none() {
                return Ok(response);
            }
            self.pending.push_back(response);
        }
        self.stop();
        bail!("等待 Codex 请求 {id} 响应超时")
    }

    /// An idle poll returns None and leaves the connection open.
    pub fn read_event(&mut self, timeout: Duration) -> Result<Option<Value>> {
        if let Some(packet) = self.pending.pop_front() {
            return Ok(Some(packet));
        }
        self.receive(timeout)
    }

    fn next_id(&mut self) -> u64 {
        self.last_id += 1;
        self.last_id
    }

    /// Base instructions belong to the thread, never to a user input item.
    pub fn open_thread(
        &mut self,
        native_id: Option<&str>,
        cwd: &str,
        model: &str,
        base: &str,
        project_id: &str,
    ) -> Result<String> {
        let id = self.next_id();
        let packet = match native_id {
            Some(thread) => codex::thread_resume(id, thread, cwd, model, base),
            None => codex::thread_start(id, cwd, model, base, project_id),
        };
        let reply = self.request(&packet)?;
        let thread = codex::rpc_result(id, &reply)?["thread"]["id"]
            .as_str()
            .filter(|s| !s.is_empty())
            .context("Codex 未返回会话 ID")?;
        if native_id.is_some_and(|expected| expected != thread) {
            bail!("Codex 恢复的会话与指定会话不符");
        }
        Ok(thread.into())
    }

    pub fn start_turn(
        &mut self,
        thread: &str,
        model: &str,
        effort: &str,
        input: &AgentRequest,
    ) -> Result<codex::Turn> {
        let id = self.next_id();
        let reply = self.request(&codex::turn_start(id, thread, model, effort, input))?;
        let turn = codex::rpc_result(id, &reply)?["turn"]["id"]
            .as_str()
            .filter(|s| !s.is_empty())
            .context("Codex 未返回回合 ID")?;
        Ok(codex::Turn::new(thread, turn))
    }

    pub fn steer(&mut self, turn: &codex::Turn, input: &AgentRequest) -> Result<SteerResult> {
        let id = self.next_id();
        let reply = self.request(&codex::turn_steer(
            id,
            &turn.thread_id,
            &turn.turn_id,
            input,
        ))?;
        Ok(codex::steer_result(id, &turn.turn_id, &reply))
    }

    pub fn interrupt(&mut self, turn: &codex::Turn) -> Result<()> {
        let id = self.next_id();
        let reply = self.request(&codex::turn_interrupt(id, &turn.thread_id, &turn.turn_id))?;
        codex::rpc_result(id, &reply)?;
        Ok(())
    }

    pub fn archive(&mut self, thread: &str) -> Result<()> {
        let id = self.next_id();
        let reply = self.request(&codex::thread_archive(id, thread))?;
        codex::rpc_result(id, &reply)?;
        Ok(())
    }

    pub fn models(&mut self) -> Result<Vec<String>> {
        Ok(self.models_with_efforts()?.0)
    }

    pub fn models_with_efforts(&mut self) -> Result<(Vec<String>, ModelEfforts)> {
        let mut names = Vec::new();
        let mut efforts_by_model = BTreeMap::new();
        let mut params = json!({"includeHidden":false});
        loop {
            let id = self.next_id();
            let response = self.request(&json!({"id":id,"method":"model/list","params":params}))?;
            let result = codex::rpc_result(id, &response)?;
            for model in result["data"]
                .as_array()
                .context("Codex 模型列表缺少 data")?
            {
                let model_id = model["id"]
                    .as_str()
                    .context("Codex 模型缺少 ID")?
                    .to_owned();
                let supported: Vec<String> = model["supportedReasoningEfforts"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|item| item["reasoningEffort"].as_str().map(str::to_owned))
                    .collect();
                if !supported.is_empty() {
                    efforts_by_model.insert(model_id.clone(), supported);
                }
                names.push(model_id);
            }
            let Some(cursor) = result["nextCursor"].as_str().filter(|s| !s.is_empty()) else {
                break;
            };
            params["cursor"] = cursor.into();
        }
        Ok((names, efforts_by_model))
    }

    pub fn rate_limits(&mut self) -> Option<RateLimits> {
        let id = self.next_id();
        let response = self
            .request(&json!({"id":id,"method":"account/rateLimits/read","params":{}}))
            .ok()?;
        let result = codex::rpc_result(id, &response).ok()?;
        let limits = result.get("rateLimits").unwrap_or(result);
        let parsed: RateLimits = serde_json::from_value(limits.clone()).ok()?;
        (parsed.primary.is_some() || parsed.secondary.is_some()).then_some(parsed)
    }

    fn stop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl Drop for CodexClient {
    fn drop(&mut self) {
        self.stop();
    }
}

pub fn probe(executable: &Path, timeout: Duration) -> Result<Vec<String>> {
    CodexClient::connect(executable, timeout)?.models()
}

pub fn probe_info(executable: &Path, timeout: Duration) -> Result<ProbeInfo> {
    let mut client = CodexClient::connect(executable, timeout)?;
    let (models, model_efforts) = client.models_with_efforts()?;
    let rate_limits = client.rate_limits();
    Ok(ProbeInfo {
        models,
        model_efforts,
        rate_limits,
    })
}

#[test]
fn only_sandboxed_connect_uses_the_workspace_write_override() {
    let dir = Path::new("sample-workspace");
    let sandboxed = CodexClient::app_server(Path::new("unstarted"), Some(dir));
    assert_eq!(sandboxed.get_current_dir(), Some(dir));
    let policy = r#"sandbox_mode="workspace-write""#;
    assert!(sandboxed.get_args().any(|arg| arg == policy));
    let normal = CodexClient::app_server(Path::new("unstarted"), None);
    assert!(normal.get_current_dir().is_none());
    assert!(!normal.get_args().any(|arg| arg == policy));
}
