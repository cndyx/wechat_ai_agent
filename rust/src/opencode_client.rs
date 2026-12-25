//! OpenCode v2 HTTP + SSE client. Connects to an existing local/remote OpenCode
//! server or spawns a dedicated loopback `opencode serve` child process.
use crate::agents::{AgentRequest, opencode};
use crate::session::SteerResult;
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader},
    net::TcpListener,
    path::Path,
    process::{Child, Command, Stdio},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, RecvTimeoutError},
    },
    time::{Duration, Instant},
};
use ureq::{Agent, http::Uri};

pub struct OpenCodeClient {
    base_url: String,
    agent: Agent,
    child: Option<Child>,
    events: Receiver<Result<Value>>,
    stop: Arc<AtomicBool>,
}

fn validate_base_url(base_url: &str) -> Result<String> {
    let trimmed = base_url.trim().trim_end_matches('/');
    let uri: Uri = trimmed
        .parse()
        .map_err(|_| anyhow::anyhow!("OpenCode 服务地址无效"))?;
    let scheme = uri.scheme_str().unwrap_or_default();
    let host = uri.host().unwrap_or_default();
    let loopback = scheme == "http" && matches!(host, "127.0.0.1" | "localhost");
    let https = scheme == "https" && !host.is_empty();
    ensure!(
        (loopback || https) && !trimmed.contains(['@', '?', '#']),
        "OpenCode 服务地址不受支持 · {trimmed}"
    );
    Ok(trimmed.to_owned())
}

fn build_agent(base_url: &str, timeout: Option<Duration>) -> Agent {
    let mut cfg = Agent::config_builder()
        .http_status_as_error(false)
        .max_redirects(0);
    if base_url.starts_with("http://") {
        cfg = cfg.proxy(None);
    }
    if let Some(timeout) = timeout {
        cfg = cfg.timeout_global(Some(timeout));
    }
    cfg.build().into()
}

fn free_loopback_port() -> Result<u16> {
    let listener = TcpListener::bind("127.0.0.1:0").context("无法分配本机 OpenCode 端口")?;
    Ok(listener.local_addr()?.port())
}

fn wait_ready(agent: &Agent, base_url: &str, child: &mut Child, timeout: Duration) -> Result<()> {
    let started = Instant::now();
    let health = format!("{base_url}/api/health");
    let sessions = format!("{base_url}/api/session");
    while started.elapsed() < timeout {
        if let Some(status) = child.try_wait()? {
            bail!("OpenCode 服务进程提前退出 ({status})");
        }
        if let Ok(resp) = agent.get(&health).call()
            && resp.status().is_success()
        {
            return Ok(());
        }
        if let Ok(resp) = agent.get(&sessions).call()
            && resp.status().is_success()
        {
            return Ok(());
        }
        std::thread::sleep(Duration::from_millis(120));
    }
    bail!("等待 OpenCode 服务启动超时")
}

fn spawn_sse(base_url: String, stop: Arc<AtomicBool>) -> Receiver<Result<Value>> {
    let (tx, rx) = mpsc::channel();
    let url = format!("{base_url}/api/event");
    let stream_agent = build_agent(&base_url, None);
    std::thread::spawn(move || {
        while !stop.load(Ordering::Acquire) {
            let response = match stream_agent
                .get(&url)
                .header("Accept", "text/event-stream")
                .call()
            {
                Ok(resp) if resp.status().is_success() => resp,
                Ok(resp) => {
                    let _ = tx.send(Err(anyhow::anyhow!(
                        "OpenCode 事件流拒绝连接 HTTP {}",
                        resp.status().as_u16()
                    )));
                    return;
                }
                Err(err) => {
                    if !stop.load(Ordering::Acquire) {
                        let _ = tx.send(Err(anyhow::anyhow!("OpenCode 事件流连接失败 · {err}")));
                    }
                    return;
                }
            };
            let mut reader = BufReader::new(response.into_body().into_reader());
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) => break,
                    Ok(_) => {
                        let trimmed = line.trim_end_matches(['\r', '\n']);
                        if let Some(data) = trimmed.strip_prefix("data:") {
                            let data = data.trim();
                            if data.is_empty() {
                                continue;
                            }
                            let parsed = serde_json::from_str::<Value>(data)
                                .context("OpenCode SSE 事件不是有效的 JSON");
                            if tx.send(parsed).is_err() {
                                return;
                            }
                        }
                    }
                    Err(err) => {
                        if !stop.load(Ordering::Acquire) {
                            let _ = tx.send(Err(anyhow::anyhow!("读取 OpenCode 事件流失败 · {err}")));
                        }
                        return;
                    }
                }
            }
            if stop.load(Ordering::Acquire) {
                return;
            }
            std::thread::sleep(Duration::from_millis(150));
        }
    });
    rx
}

impl OpenCodeClient {
    /// Connect to an already-running OpenCode HTTP server (used by tests and external daemons).
    pub fn connect_url(base_url: &str, timeout: Duration) -> Result<Self> {
        let base_url = validate_base_url(base_url)?;
        let agent = build_agent(&base_url, Some(timeout));
        let stop = Arc::new(AtomicBool::new(false));
        let events = spawn_sse(base_url.clone(), Arc::clone(&stop));
        Ok(Self {
            base_url,
            agent,
            child: None,
            events,
            stop,
        })
    }

    /// Spawn a dedicated local `opencode serve` child bound to loopback.
    pub fn connect(executable: &Path, timeout: Duration) -> Result<Self> {
        let port = free_loopback_port()?;
        let base_url = format!("http://127.0.0.1:{port}");
        let mut cmd = Command::new(executable);
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000);
        }
        let mut child = cmd
            .args(["serve", "--hostname", "127.0.0.1", "--port", &port.to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .context("启动 OpenCode 服务失败")?;
        let agent = build_agent(&base_url, Some(timeout));
        if let Err(err) = wait_ready(&agent, &base_url, &mut child, timeout) {
            let _ = child.kill();
            let _ = child.wait();
            return Err(err);
        }
        let stop = Arc::new(AtomicBool::new(false));
        let events = spawn_sse(base_url.clone(), Arc::clone(&stop));
        Ok(Self {
            base_url,
            agent,
            child: Some(child),
            events,
            stop,
        })
    }

    pub fn open_session(
        &mut self,
        native_id: Option<&str>,
        cwd: &str,
        title: &str,
        model: &str,
        base: &str,
    ) -> Result<String> {
        if let Some(existing) = native_id {
            let url = format!("{}/api/session/{existing}", self.base_url);
            let resp = self
                .agent
                .get(&url)
                .call()
                .context("检查 OpenCode 已有会话失败")?;
            ensure!(
                resp.status().is_success(),
                "OpenCode 已有会话不可用 (HTTP {})",
                resp.status().as_u16()
            );
            return Ok(existing.to_owned());
        }
        let mut body = opencode::create_session(cwd, title, model);
        if !base.trim().is_empty() {
            body["system"] = json!(base);
        }
        let url = format!("{}/api/session", self.base_url);
        let mut resp = self
            .agent
            .post(&url)
            .send_json(&body)
            .context("创建 OpenCode 会话失败")?;
        ensure!(
            resp.status().is_success(),
            "创建 OpenCode 会话被拒绝 (HTTP {})",
            resp.status().as_u16()
        );
        let payload: Value = resp
            .body_mut()
            .read_json()
            .context("OpenCode 会话响应不是有效 JSON")?;
        let id = payload["id"]
            .as_str()
            .or_else(|| payload["sessionID"].as_str())
            .filter(|s| !s.is_empty())
            .context("OpenCode 未返回会话 ID")?;
        Ok(id.to_owned())
    }

    pub fn start_turn(
        &mut self,
        session_id: &str,
        input: &AgentRequest,
    ) -> Result<opencode::Stream> {
        let body = opencode::prompt(input, false)?;
        let url = format!("{}/api/session/{session_id}/prompt", self.base_url);
        let resp = self
            .agent
            .post(&url)
            .send_json(&body)
            .context("提交 OpenCode 提示词失败")?;
        ensure!(
            resp.status().is_success(),
            "OpenCode 拒绝提交回合 (HTTP {})",
            resp.status().as_u16()
        );
        Ok(opencode::Stream::new(session_id))
    }

    pub fn steer(&mut self, session_id: &str, input: &AgentRequest) -> Result<SteerResult> {
        let body = opencode::prompt(input, true)?;
        let url = format!("{}/api/session/{session_id}/prompt", self.base_url);
        match self.agent.post(&url).send_json(&body) {
            Ok(resp) if resp.status().is_success() => Ok(SteerResult::Accepted),
            Ok(resp) if matches!(resp.status().as_u16(), 400 | 404 | 409) => {
                Ok(SteerResult::Declined)
            }
            Ok(_) | Err(_) => Ok(SteerResult::Unknown),
        }
    }

    pub fn interrupt(&mut self, session_id: &str) -> Result<()> {
        let url = format!("{}/api/session/{session_id}/interrupt", self.base_url);
        let resp = self
            .agent
            .post(&url)
            .send_json(json!({}))
            .context("中止 OpenCode 回合失败")?;
        ensure!(
            resp.status().is_success(),
            "OpenCode 中止回合失败 (HTTP {})",
            resp.status().as_u16()
        );
        Ok(())
    }

    pub fn archive(&mut self, session_id: &str) -> Result<()> {
        let url = format!("{}/api/session/{session_id}", self.base_url);
        let resp = self
            .agent
            .delete(&url)
            .call()
            .context("清理 OpenCode 会话失败")?;
        ensure!(
            resp.status().is_success() || resp.status().as_u16() == 404,
            "OpenCode 删除会话失败 (HTTP {})",
            resp.status().as_u16()
        );
        Ok(())
    }

    pub fn read_event(&mut self, timeout: Duration) -> Result<Option<Value>> {
        match self.events.recv_timeout(timeout) {
            Ok(event) => event.map(Some),
            Err(RecvTimeoutError::Timeout) => Ok(None),
            Err(RecvTimeoutError::Disconnected) => bail!("OpenCode 事件流已关闭"),
        }
    }

    pub fn models(&mut self) -> Result<Vec<String>> {
        let mut names = Vec::new();
        for endpoint in ["/api/provider", "/api/models"] {
            let url = format!("{}{endpoint}", self.base_url);
            let Ok(mut resp) = self.agent.get(&url).call() else {
                continue;
            };
            if !resp.status().is_success() {
                continue;
            }
            let Ok(value) = resp.body_mut().read_json::<Value>() else {
                continue;
            };
            extract_model_names(&value, &mut names);
            if !names.is_empty() {
                break;
            }
        }
        names.sort();
        names.dedup();
        Ok(names)
    }
}

fn extract_model_names(value: &Value, out: &mut Vec<String>) {
    if let Some(items) = value.as_array() {
        for item in items {
            if let Some(id) = item.as_str() {
                out.push(id.to_owned());
            } else if let Some(id) = item["id"].as_str() {
                if let Some(models) = item["models"].as_object() {
                    for model_id in models.keys() {
                        out.push(format!("{id}/{model_id}"));
                    }
                } else if let Some(models) = item["models"].as_array() {
                    for model in models {
                        if let Some(m) = model["id"].as_str().or_else(|| model.as_str()) {
                            out.push(format!("{id}/{m}"));
                        }
                    }
                } else {
                    out.push(id.to_owned());
                }
            }
        }
        return;
    }
    if let Some(providers) = value.get("providers").or_else(|| value.get("all")) {
        extract_model_names(providers, out);
    }
    if let Some(data) = value.get("data") {
        extract_model_names(data, out);
    }
}

impl Drop for OpenCodeClient {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(mut child) = self.child.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

pub fn probe(executable: &Path, timeout: Duration) -> Result<Vec<String>> {
    OpenCodeClient::connect(executable, timeout)?.models()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::agents::AgentEvent;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::mpsc;

    #[test]
    fn validates_loopback_and_https_urls_only() {
        assert!(validate_base_url("http://127.0.0.1:4096/").is_ok());
        assert!(validate_base_url("https://opencode.example.com").is_ok());
        assert!(validate_base_url("http://example.com:4096").is_err());
        assert!(validate_base_url("http://127.0.0.1:4096?x=1").is_err());
    }

    fn read_http_first_line(stream: &mut std::net::TcpStream) -> String {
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
        String::from_utf8_lossy(&data)
            .lines()
            .next()
            .unwrap_or("")
            .to_owned()
    }

    #[test]
    fn mock_http_and_sse_roundtrip_creates_steers_and_completes_turn() -> Result<()> {
        let listener = TcpListener::bind("127.0.0.1:0")?;
        let addr = listener.local_addr()?;
        let (sse_tx, sse_rx) = mpsc::channel::<String>();
        let server = std::thread::spawn(move || {
            let mut sse_rx = Some(sse_rx);
            for mut stream in listener.incoming().flatten() {
                let first = read_http_first_line(&mut stream);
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
                    let body = r#"{"id":"oc-sess-1"}"#;
                    let _ = write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.flush();
                } else if first.starts_with("POST /api/session/oc-sess-1/prompt ") {
                    let body = r#"{"ok":true}"#;
                    let _ = write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.flush();
                } else if first.starts_with("GET /api/provider ") {
                    let body = r#"{"providers":[{"id":"openai","models":{"gpt-5":{}}}]}"#;
                    let _ = write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.flush();
                } else if first.starts_with("DELETE /api/session/oc-sess-1 ") {
                    let _ = stream.write_all(
                        b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                    );
                    let _ = stream.flush();
                    break;
                }
            }
        });

        let mut client =
            OpenCodeClient::connect_url(&format!("http://{addr}"), Duration::from_secs(3))?;
        assert_eq!(client.models()?, vec!["openai/gpt-5"]);
        let sid = client.open_session(None, "C:/work", "测试", "openai/gpt-5", "sys")?;
        assert_eq!(sid, "oc-sess-1");
        let req = AgentRequest {
            prompt: "hello".into(),
            images: vec![],
        };
        let mut stream = client.start_turn(&sid, &req)?;
        assert_eq!(client.steer(&sid, &req)?, SteerResult::Accepted);

        sse_tx.send(
            "data: {\"type\":\"session.text.ended\",\"data\":{\"sessionID\":\"oc-sess-1\",\"text\":\"done\"}}\n\n".into(),
        )?;
        sse_tx.send(
            "data: {\"type\":\"session.execution.succeeded\",\"data\":{\"sessionID\":\"oc-sess-1\"}}\n\n".into(),
        )?;

        let mut completed = None;
        for _ in 0..10 {
            if let Some(pkt) = client.read_event(Duration::from_secs(1))?
                && let Some(AgentEvent::Completed(text)) = stream.event(&pkt)
            {
                completed = Some(text);
                break;
            }
        }
        assert_eq!(completed.as_deref(), Some("done"));
        client.archive(&sid)?;
        drop(sse_tx);
        drop(client);
        let _ = server.join();
        Ok(())
    }
}
