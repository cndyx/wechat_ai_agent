//! One iLink private conversation. Clone once for the poller. It owns the
//! cursor, the sending thread shares its HTTP pool and verified quote cache.
use crate::{
    channels::{self, Media},
    delivery::{Receipt, Status, ilink_receipt},
    message::{Message, MessageItem},
};
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::VecDeque,
    fs, io,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex,
        mpsc::{self, RecvTimeoutError, TryRecvError},
    },
    thread,
    time::Duration,
};
use ureq::{Agent, http::Uri};

mod media;

pub const BASE_URL: &str = "https://ilinkai.weixin.qq.com";
const HISTORY: usize = 512;
const TYPING_INTERVAL: Duration = Duration::from_secs(5);

/// RAII guard that keeps iLink "typing..." active on a background thread until dropped.
pub struct TypingGuard {
    stop: Option<mpsc::Sender<()>>,
}

impl Drop for TypingGuard {
    fn drop(&mut self) {
        self.stop.take();
    }
}

#[derive(Clone, Serialize, Deserialize)]
pub struct Login {
    pub bot_token: String,
    pub ilink_bot_id: String,
    pub ilink_user_id: String,
    #[serde(default)]
    pub baseurl: String,
}

pub fn account_id(bot_id: &str) -> String {
    format!("{:x}", Sha256::digest(bot_id.as_bytes()))[..16].to_string()
}

impl Login {
    fn base(&self) -> &str {
        if self.baseurl.is_empty() {
            BASE_URL
        } else {
            self.baseurl.trim_end_matches('/')
        }
    }

    pub fn validate_remote(&self) -> Result<()> {
        self.validate(false)
    }

    fn validate(&self, allow_mock: bool) -> Result<()> {
        ensure!(
            !self.bot_token.is_empty()
                && !self.ilink_bot_id.is_empty()
                && !self.ilink_user_id.is_empty(),
            "iLink 登录信息不完整"
        );
        let uri: Uri = self
            .base()
            .parse()
            .map_err(|_| anyhow::anyhow!("iLink 地址无效"))?;
        let host = uri.host().unwrap_or_default();
        let authority = uri.authority().context("iLink 缺少主机名")?.as_str();
        let remote = uri.scheme_str() == Some("https")
            && (host == "ilinkai.weixin.qq.com" || host.ends_with(".ilinkai.weixin.qq.com"))
            && (authority == host || authority == format!("{host}:443"));
        let mock = allow_mock
            && uri.scheme_str() == Some("http")
            && uri
                .port_u16()
                .is_some_and(|port| authority == format!("127.0.0.1:{port}"));
        ensure!(
            (remote || mock) && !self.base().contains(['@', '?', '#']),
            "iLink 服务地址不受支持"
        );
        Ok(())
    }
}

#[cfg(windows)]
fn dpapi(data: &[u8], protect: bool) -> Result<Vec<u8>> {
    use std::ptr::{null, null_mut};
    use windows_sys::Win32::{
        Foundation::LocalFree,
        Security::Cryptography::{
            CRYPT_INTEGER_BLOB as Blob, CRYPTPROTECT_UI_FORBIDDEN as FLAGS, CryptProtectData,
            CryptUnprotectData,
        },
    };
    let blob = |bytes: &[u8]| -> Result<Blob> {
        Ok(Blob {
            cbData: bytes.len().try_into()?,
            pbData: bytes.as_ptr().cast_mut(),
        })
    };
    let input = blob(data)?;
    let entropy = blob(b"AgentBridge/ilink/v1")?;
    let mut output = Blob::default();
    // DPAPI borrows both input buffers and allocates the result with LocalAlloc.
    // Same per-user scope and entropy as Bridge 1.x. Never allow an interactive prompt.
    unsafe {
        let ok = if protect {
            CryptProtectData(&input, null(), &entropy, null(), null(), FLAGS, &mut output)
        } else {
            CryptUnprotectData(
                &input,
                null_mut(),
                &entropy,
                null(),
                null(),
                FLAGS,
                &mut output,
            )
        };
        ensure!(
            ok != 0 && !output.pbData.is_null(),
            "无法使用当前 Windows 用户保护或读取 iLink 登录"
        );
        let bytes = std::slice::from_raw_parts(output.pbData, output.cbData as usize).to_vec();
        LocalFree(output.pbData.cast());
        Ok(bytes)
    }
}

#[cfg(not(windows))]
fn dpapi(_: &[u8], _: bool) -> Result<Vec<u8>> {
    anyhow::bail!("iLink 登录文件需要 Windows DPAPI")
}

fn replace(path: &Path, bytes: &[u8]) -> Result<()> {
    let temp = path.with_extension("tmp");
    fs::write(&temp, bytes)?;
    fs::rename(temp, path)?;
    Ok(())
}

pub fn save_login(account_dir: &Path, login: &Login) -> Result<()> {
    login.validate(true)?;
    let encrypted = dpapi(&serde_json::to_vec(login)?, true)?;
    fs::create_dir_all(account_dir)?;
    replace(&account_dir.join("login.dpapi"), &encrypted)
}

pub fn load_login(account_dir: &Path) -> Result<Login> {
    let encrypted = fs::read(account_dir.join("login.dpapi")).context("无法读取 iLink 登录文件")?;
    let login: Login = serde_json::from_slice(&dpapi(&encrypted, false)?)
        .map_err(|_| anyhow::anyhow!("iLink 登录文件格式错误"))?;
    login.validate(true)?;
    Ok(login)
}

fn read_object(path: &Path) -> Result<Value> {
    match fs::read(path) {
        Ok(bytes) => {
            let value: Value = serde_json::from_slice(&bytes)?;
            ensure!(value.is_object(), "iLink 状态格式错误");
            Ok(value)
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(json!({})),
        Err(e) => Err(e.into()),
    }
}

#[derive(Clone)]
pub struct Client {
    agent: Agent,
    login: Arc<Login>,
    account: String,
    source: String,
    dir: PathBuf,
    cursor: String,
    ready: bool,
    dirty: bool,
    seen: VecDeque<String>,
    references: Arc<Mutex<Value>>,
    timeout: Option<Duration>,
}

impl Client {
    pub fn new(account: &str, login: Login, account_dir: &Path) -> Result<Self> {
        login.validate(true)?;
        ensure!(
            account == account_id(&login.ilink_bot_id),
            "iLink 登录与接入账号不匹配"
        );
        let mut config = Agent::config_builder()
            .http_status_as_error(false)
            .max_redirects(0);
        if login.base().starts_with("http://") {
            config = config.proxy(None); // Loopback tests must never pass through an environment proxy.
        }
        fs::create_dir_all(account_dir)?;
        let saved = read_object(&account_dir.join("cursor.json"))?;
        let cursor = if saved["bot_id"] == login.ilink_bot_id {
            saved["cursor"].as_str().unwrap_or_default().into()
        } else {
            String::new()
        };
        let references = read_object(&account_dir.join("references.json"))?;
        Ok(Self {
            agent: config.build().into(),
            source: format!("ilink:{account}:{}", login.ilink_user_id),
            login: Arc::new(login),
            account: account.into(),
            dir: std::path::absolute(account_dir)?,
            cursor,
            ready: false,
            dirty: false,
            seen: VecDeque::new(),
            references: Arc::new(Mutex::new(references)),
            timeout: None,
        })
    }

    pub fn source_id(&self) -> &str {
        &self.source
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        self.timeout = Some(timeout);
        self
    }

    /// Advance the persisted cursor only after the caller has accepted the batch.
    pub fn commit(&mut self) -> Result<()> {
        if self.dirty {
            let state = json!({"bot_id":self.login.ilink_bot_id, "cursor":self.cursor});
            replace(&self.dir.join("cursor.json"), &serde_json::to_vec(&state)?)?;
            self.dirty = false;
        }
        Ok(())
    }

    fn post(
        &self,
        endpoint: &str,
        mut body: Value,
        seconds: u64,
    ) -> Result<(Receipt, Value), ureq::Error> {
        let login = &self.login;
        let mut random = [0; 16];
        getrandom::fill(&mut random)
            .map_err(|_| ureq::Error::Io(io::Error::other("随机数不可用")))?;
        let uin = STANDARD.encode(u32::from_ne_bytes(random[..4].try_into().unwrap()).to_string());
        if endpoint == "sendmessage" {
            let nonce = random[4..]
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect::<String>();
            body["msg"]["client_id"] = json!(format!("bridge-{nonce}"));
        }
        body["base_info"] =
            json!({"channel_version":concat!("agent-bridge/",env!("CARGO_PKG_VERSION"))});
        let timeout = self.timeout.unwrap_or(Duration::from_secs(seconds));
        let mut response = self
            .agent
            .post(format!("{}/ilink/bot/{endpoint}", login.base()))
            .header("AuthorizationType", "ilink_bot_token")
            .header("Authorization", format!("Bearer {}", login.bot_token))
            .header("X-WECHAT-UIN", &uin)
            .config()
            .timeout_recv_response(Some(timeout))
            .timeout_global(Some(timeout + Duration::from_secs(5)))
            .build()
            .send_json(&body)?;
        let http = response.status().as_u16();
        let result = response
            .body_mut()
            .read_json::<Value>()
            .unwrap_or(Value::Null);
        let mut sensitive = vec![
            login.bot_token.as_str(),
            &login.ilink_bot_id,
            &login.ilink_user_id,
            &uin,
        ];
        // Platform diagnostics can echo nested fields, including CDN references.
        fn collect<'a>(data: &'a Value, values: &mut Vec<&'a str>) {
            match data {
                Value::String(s) => values.push(s),
                Value::Object(o) => o.values().for_each(|v| collect(v, values)),
                Value::Array(a) => a.iter().for_each(|v| collect(v, values)),
                _ => {}
            }
        }
        collect(&body, &mut sensitive);
        let mut receipt = ilink_receipt(http, &result, &sensitive);
        if receipt.status == Status::Unknown
            && (200..300).contains(&http)
            && receipt.error.is_empty()
        {
            receipt.error = "iLink 回执格式无效".into();
        }
        Ok((receipt, result))
    }

    fn remember(&self, id: &Value, text: &str, sent: bool, cc_session_id: Option<&str>) {
        let id = match id {
            Value::String(s) => s.clone(),
            Value::Number(n) => n.to_string(),
            _ => return,
        };
        let Some(key) = channels::ilink_reference_key(
            &self.account,
            &self.login.ilink_bot_id,
            &self.login.ilink_user_id,
            &id,
        ) else {
            return;
        };
        if text.trim().is_empty() {
            return;
        }
        let mut cache = self.references.lock().unwrap();
        let records = cache.as_object_mut().unwrap();
        let mut record = json!({"text":text, "sent":sent});
        if sent {
            record["cc_session_id"] = json!(cc_session_id.unwrap_or_default());
        }
        records.insert(key, record);
        while records.len() > HISTORY {
            let oldest = records.keys().next().unwrap().clone();
            records.shift_remove(&oldest);
        }
        // A confirmed send stays confirmed even if its local reference could not be persisted.
        if replace(
            &self.dir.join("references.json"),
            &serde_json::to_vec(&*cache).unwrap(),
        )
        .is_err()
        {
            eprintln!("iLink 引用缓存写入失败");
        }
    }

    fn get_updates(&self) -> Result<Option<Value>> {
        let (receipt, result) =
            match self.post("getupdates", json!({"get_updates_buf":self.cursor}), 40) {
                Ok(pair) => pair,
                Err(ureq::Error::Timeout(ureq::Timeout::RecvResponse)) => return Ok(None),
                Err(ureq::Error::Timeout(_)) => anyhow::bail!("iLink getupdates 连接超时"),
                Err(_) => anyhow::bail!("iLink getupdates 请求失败"),
            };
        ensure!(
            receipt.status == Status::Sent,
            "iLink getupdates HTTP {} ret={:?} errcode={:?} {}",
            receipt.http,
            receipt.ret,
            receipt.errcode,
            receipt.error
        );
        ensure!(
            result.get("msgs").is_none_or(Value::is_array),
            "iLink getupdates 消息格式无效"
        );
        Ok(Some(result))
    }

    /// Establish a new account's starting point without downloading historical media.
    pub(crate) fn initial_cursor(&self) -> Result<String> {
        let result = self.get_updates()?.context("等待 iLink 首次同步超时")?;
        result["get_updates_buf"]
            .as_str()
            .filter(|value| !value.is_empty())
            .map(str::to_owned)
            .context("iLink 首次同步未返回读取进度")
    }

    /// Context tokens travel with their exact inbound messages, never in model input.
    pub fn poll(&mut self) -> Result<Vec<(Message, String)>> {
        let Some(result) = self.get_updates()? else {
            return Ok(Vec::new());
        };
        if !self.ready {
            eprintln!("iLink 已就绪 · {}", self.account);
            self.ready = true;
        }
        let mut batch = Vec::new();
        for raw in result["msgs"].as_array().into_iter().flatten() {
            if raw["message_type"] != 1 || raw["from_user_id"] != self.login.ilink_user_id {
                continue;
            }
            let Some(token) = raw["context_token"].as_str().filter(|s| !s.is_empty()) else {
                continue;
            };
            let Ok(mut message) = channels::ilink(
                &self.account,
                &self.login.ilink_bot_id,
                raw,
                &self.references.lock().unwrap(),
                &Media::new(),
            ) else {
                continue;
            };
            if self.seen.contains(&message.id) {
                continue;
            }
            self.seen.push_back(message.id.clone());
            if self.seen.len() > HISTORY {
                self.seen.pop_front();
            }
            self.download_items(raw, &mut message);
            let text = message
                .items
                .iter()
                .filter_map(|item| match item {
                    MessageItem::Text { text } => Some(text.as_str()),
                    _ => None,
                })
                .collect::<Vec<_>>()
                .join("\n");
            self.remember(&raw["message_id"], &text, false, None);
            batch.push((message, token.to_owned()));
        }
        if let Some(cursor) = result["get_updates_buf"].as_str()
            && !cursor.is_empty()
            && self.cursor != cursor
        {
            self.cursor = cursor.into();
            self.dirty = true;
        }
        Ok(batch)
    }

    /// A timeout cannot prove non-delivery. Do not resubmit the message.
    pub fn send(
        &self,
        text: &str,
        context_token: Option<&str>,
        cc_session_id: Option<&str>,
    ) -> Receipt {
        let item = json!({"type":1,"text_item":{"text":text}});
        let (receipt, result) = self.send_item(item, context_token);
        if receipt.status == Status::Sent {
            self.remember(&result["message_id"], text, true, cc_session_id);
        }
        receipt
    }

    pub fn typing_ticket(&self, context_token: Option<&str>) -> Result<String> {
        let mut body = json!({"ilink_user_id": self.login.ilink_user_id});
        if let Some(token) = context_token.filter(|s| !s.is_empty()) {
            body["context_token"] = json!(token);
        }
        let (receipt, result) = self
            .post("getconfig", body, 5)
            .map_err(|_| anyhow::anyhow!("iLink getconfig 请求失败"))?;
        ensure!(
            receipt.status == Status::Sent,
            "iLink getconfig 未确认 · {}",
            receipt.error
        );
        Ok(result["typing_ticket"]
            .as_str()
            .unwrap_or_default()
            .to_owned())
    }

    pub fn send_typing(&self, ticket: &str, status: u8) -> Result<()> {
        let body = json!({
            "ilink_user_id": self.login.ilink_user_id,
            "typing_ticket": ticket,
            "status": status,
        });
        let (receipt, _) = self
            .post("sendtyping", body, 5)
            .map_err(|_| anyhow::anyhow!("iLink sendtyping 请求失败"))?;
        ensure!(
            receipt.status == Status::Sent,
            "iLink sendtyping 未确认 · {}",
            receipt.error
        );
        Ok(())
    }

    /// Start periodic iLink "typing..." heartbeats (`status: 1`) until the guard drops (`status: 2`).
    /// Failures are ignored so typing never disrupts or blocks the owning model turn.
    pub fn start_typing(&self, context_token: Option<&str>) -> TypingGuard {
        let client = self.clone();
        let token = context_token
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
        let (tx, rx) = mpsc::channel::<()>();
        thread::spawn(move || {
            let Ok(ticket) = client.typing_ticket(token.as_deref()) else {
                return;
            };
            if ticket.is_empty() {
                return;
            }
            loop {
                match rx.try_recv() {
                    Ok(()) | Err(TryRecvError::Disconnected) => break,
                    Err(TryRecvError::Empty) => {}
                }
                if client.send_typing(&ticket, 1).is_err() {
                    break;
                }
                match rx.recv_timeout(TYPING_INTERVAL) {
                    Err(RecvTimeoutError::Timeout) => continue,
                    Ok(()) | Err(RecvTimeoutError::Disconnected) => break,
                }
            }
            let _ = client.send_typing(&ticket, 2);
        });
        TypingGuard { stop: Some(tx) }
    }

    fn send_item(&self, item: Value, context_token: Option<&str>) -> (Receipt, Value) {
        let mut msg = json!({
            "from_user_id":"", "to_user_id":self.login.ilink_user_id,
            "message_type":2, "message_state":2,
            "item_list":[item],
        });
        if let Some(token) = context_token.filter(|s| !s.is_empty()) {
            msg["context_token"] = json!(token);
        }
        self.post("sendmessage", json!({"msg":msg}), 20)
            .unwrap_or_else(|e| {
                (
                    Receipt {
                        status: Status::Unknown,
                        http: 0,
                        ret: None,
                        errcode: None,
                        error: if matches!(e, ureq::Error::Timeout(_)) {
                            "iLink 发送超时"
                        } else {
                            "iLink 发送结果未确认"
                        }
                        .into(),
                    },
                    Value::Null,
                )
            })
    }
}
