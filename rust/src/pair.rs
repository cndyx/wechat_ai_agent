//! iLink onboarding. QR and login data stay out of the config and logs.
use crate::{
    config::Config,
    ilink::{self, BASE_URL, Client, Login},
    model::{Channel, Contact, ContactKind, Platform, SessionConfig},
};
use anyhow::{Context, Result, bail, ensure};
use qrcode::{Color, QrCode, render::unicode::Dense1x2};
use serde_json::{Value, json};
use std::{
    fs::{self, File},
    io::{self, IsTerminal, Write},
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
    thread::sleep,
    time::Duration,
};
use ureq::Agent;

fn request(agent: &Agent, endpoint: &str, key: &str, value: &str) -> Result<Value> {
    let request = agent
        .get(format!("{BASE_URL}/ilink/bot/{endpoint}"))
        .header("iLink-App-ClientVersion", "1")
        .query(key, value);
    let mut response = match request.call() {
        Ok(response) => response,
        Err(ureq::Error::Timeout(ureq::Timeout::RecvResponse))
            if endpoint == "get_qrcode_status" =>
        {
            return Ok(json!({"status":"wait"}));
        }
        Err(ureq::Error::StatusCode(code)) => bail!("iLink 扫码 HTTP {code}"),
        Err(_) => bail!("iLink 扫码连接失败，请检查网络"),
    };
    ensure!(response.status().is_success(), "iLink 扫码服务发生跳转");
    response
        .body_mut()
        .read_json()
        .map_err(|_| anyhow::anyhow!("无效的 iLink 扫码响应"))
}

fn qr_text(qr: &QrCode) -> String {
    // Terminal background is normally dark. Use the foreground for the quiet zone.
    qr.render::<Dense1x2>()
        .dark_color(Dense1x2::Light)
        .light_color(Dense1x2::Dark)
        .build()
}

// 24-bit uncompressed BMP, bottom-up. Eight pixels per module keep rows aligned.
fn qr_bitmap(qr: &QrCode) -> Vec<u8> {
    const SCALE: usize = 8;
    const MARGIN: usize = 4;
    let side = (qr.width() + MARGIN * 2) * SCALE;
    let size = 54 + side * side * 3;
    let mut bmp = vec![0; 54];
    bmp[..2].copy_from_slice(b"BM");
    for (offset, value) in [(2, size), (10, 54), (14, 40), (18, side), (22, side)] {
        bmp[offset..offset + 4].copy_from_slice(&(value as u32).to_le_bytes());
    }
    bmp[26] = 1;
    bmp[28] = 24;
    bmp.resize(size, 255);
    for y in 0..qr.width() {
        for x in 0..qr.width() {
            if qr[(x, y)] == Color::Dark {
                for row in 0..SCALE {
                    let line = side - 1 - (y + MARGIN) * SCALE - row;
                    let pixel = 54 + 3 * (line * side + (x + MARGIN) * SCALE);
                    bmp[pixel..pixel + 3 * SCALE].fill(0);
                }
            }
        }
    }
    bmp
}

fn check_response(reply: Value) -> Result<Option<Login>> {
    if let Some(ret) = reply.get("ret") {
        ensure!(ret == 0, "iLink 拒绝扫码请求，返回码 {:?}", ret.as_i64());
    }
    match reply["status"].as_str() {
        Some("confirmed") => {
            let login: Login =
                serde_json::from_value(reply).map_err(|_| anyhow::anyhow!("登录信息不完整"))?;
            login.validate_remote()?;
            Ok(Some(login))
        }
        Some("expired") => bail!("二维码已失效，请重新扫码"),
        Some("wait" | "scaned" | "scanned") => Ok(None),
        _ => bail!("iLink 返回了无法识别的扫码状态"),
    }
}

pub(crate) fn lock_trial(root: &Path) -> Result<File> {
    let state = root.join("state");
    let path = state.join("trial.lock");
    ensure!(
        state.canonicalize()? == root.canonicalize()?.join("state") && !path.is_symlink(),
        "试验锁必须位于独立试验目录的 state 中"
    );
    let lock = File::options()
        .create(true)
        .truncate(false)
        .write(true)
        .open(path)?;
    lock.try_lock()
        .context("试验正在运行或修改中，请先停止试验")?;
    Ok(lock)
}

// For an existing trial take the same lock as the listener before displaying a QR.
// A first scan creates no files until it is confirmed.
struct Draft<'a> {
    root: &'a Path,
    raw: Config,
    original: Option<String>,
    _lock: Option<File>,
}

impl<'a> Draft<'a> {
    fn open(root: &'a Path) -> Result<Self> {
        let path = root.join("trial.yaml");
        let original = if root.try_exists()? {
            ensure!(
                path.is_file() && !path.is_symlink(),
                "已有目录须包含独立试验的 trial.yaml"
            );
            Some(fs::read_to_string(&path)?)
        } else {
            None
        };
        let raw = match &original {
            Some(text) => Config::parse_raw(text)?,
            None => {
                let mut cfg = Config {
                    state_dir: "state".into(),
                    working_directory: "workspace".into(),
                    backend: "codex".into(),
                    ..Config::default()
                };
                cfg.roles.private =
                    "你是 DX助理，正在进行独立的对话测试。简短回答用户的问题。".into();
                cfg.templates.insert(
                    "welcome".into(),
                    "请自称 DX助理，用一句话向用户问好。".into(),
                );
                cfg
            }
        };
        let mut resolved = raw.clone();
        resolved.resolve_paths(root);
        ensure!(
            resolved.backend == "codex"
                && resolved.state_dir == root.join("state")
                && resolved.working_directory == root.join("workspace"),
            "只能修改独立试验目录中的 trial.yaml"
        );
        let lock = if original.is_some() {
            ensure!(
                resolved.working_directory.canonicalize()? == root.canonicalize()?.join("workspace"),
                "workspace 必须位于独立试验目录"
            );
            Some(lock_trial(root)?)
        } else {
            None
        };
        Ok(Self {
            root,
            raw,
            original,
            _lock: lock,
        })
    }

    fn provision(mut self, login: Login, label: Option<&str>) -> Result<String> {
        login.validate_remote()?;
        let account = ilink::account_id(&login.ilink_bot_id);
        ensure!(
            !self.raw.has_ilink_account(&account),
            "该 iLink 账号已接入，不会覆盖原登录"
        );
        let id = format!("ilink:{account}:{}", login.ilink_user_id);
        let count = self.raw.ilink_accounts().count();
        let default = if count == 0 {
            "测试".to_owned()
        } else {
            format!("测试{}", count + 1)
        };
        let name = label.unwrap_or(&default).to_owned();
        self.raw.contacts.push(Contact {
            id: format!("person-{account}"),
            name,
            kind: ContactKind::Person,
            channels: vec![Channel {
                id: id.clone(),
                platform: Platform::ILink,
                ..Channel::default()
            }],
        });
        self.commit(Some(&login))?;
        Ok(id)
    }

    fn commit(mut self, login: Option<&Login>) -> Result<()> {
        self.raw.prepare_and_validate()?;
        let text = serde_yaml_ng::to_string(&self.raw)?;
        Config::parse(&text, self.root)?;

        let root = self.root;
        let path = root.join("trial.yaml");
        let accounts = root.join("state/ilink/accounts");
        if self.original.is_none() {
            fs::create_dir(root).context("试验目录已存在，请重新运行 pair")?;
            fs::create_dir(root.join("workspace"))?;
            fs::create_dir_all(&accounts)?;
            self._lock = Some(lock_trial(root)?);
        }

        let temp = root.join("trial.yaml.tmp");
        let mut file = File::create_new(&temp).context("无法新建临时试验配置")?;
        let mut created = None;
        let result = (|| -> Result<()> {
            file.write_all(text.as_bytes())?;
            file.sync_all()?;
            drop(file);
            if let Some(login) = login {
                ensure!(
                    accounts.canonicalize()? == root.canonicalize()?.join("state/ilink/accounts"),
                    "iLink 登录目录必须位于试验目录"
                );
                let dir = accounts.join(ilink::account_id(&login.ilink_bot_id));
                fs::create_dir(&dir).context("无法新建 iLink 账号目录，不会覆盖原登录")?;
                created = Some(dir.clone());
                ilink::save_login(&dir, login)?;
            }
            if let Some(old) = &self.original {
                ensure!(
                    fs::read_to_string(&path)? == *old,
                    "试验配置已被外部修改，请重新运行命令"
                );
            }
            fs::rename(&temp, &path).context("无法写入试验配置")
        })();
        if result.is_err() {
            let _ = fs::remove_file(temp);
            if let Some(dir) = created {
                let _ = fs::remove_file(dir.join("login.dpapi"));
                let _ = fs::remove_file(dir.join("login.tmp"));
                let _ = fs::remove_dir(dir);
            }
        }
        result
    }
}

/// Bind a personal chat as a materials inbox or give a group an explicit reply destination.
pub fn bind_wechat(
    root: &Path,
    wechat_account: &str,
    source_id: &str,
    ilink_id: &str,
    label: Option<&str>,
) -> Result<()> {
    let mut draft = Draft::open(root)?;
    let owner_contact_id = draft
        .raw
        .channel(ilink_id)
        .filter(|(_, ch)| ch.platform == Platform::ILink)
        .map(|(c, _)| c.id.clone())
        .context("请指定已接入的完整 iLink 入口 ID")?;
    ensure!(
        !wechat_account.trim().is_empty()
            && Path::new(wechat_account).file_name() == Some(wechat_account.as_ref()),
        "请提供微信小号的账号目录名"
    );
    if draft.raw.wechat.is_configured() {
        ensure!(
            draft.raw.wechat.account == wechat_account,
            "当前试验已使用另一个微信小号"
        );
    } else {
        draft.raw.wechat.account = wechat_account.into();
    }
    ensure!(
        !source_id.is_empty() && !source_id.contains(':'),
        "请指定个人微信私聊 ID 或群聊 ID"
    );
    if source_id.ends_with("@chatroom") {
        draft.raw.contacts.push(Contact {
            id: format!("group-{}", ilink::account_id(source_id)),
            name: label.unwrap_or(source_id).into(),
            kind: ContactKind::Group,
            channels: vec![Channel {
                id: source_id.into(),
                platform: Platform::WeChat,
                reply_to: ilink_id.into(),
                notifications: false,
                ..Channel::default()
            }],
        });
    } else {
        let contact = draft
            .raw
            .contact_mut(&owner_contact_id)
            .context("找不到目标联系人")?;
        if let Some(name) = label {
            contact.name = name.into();
        }
        contact.channels.push(Channel {
            id: source_id.into(),
            platform: Platform::WeChat,
            session: SessionConfig {
                enabled: false,
                ..SessionConfig::default()
            },
            merge_enabled: true,
            merge_into: ilink_id.into(),
            notifications: false,
            ..Channel::default()
        });
    }
    draft.commit(None)
}

pub fn pair(root: &Path, label: Option<&str>) -> Result<()> {
    let draft = Draft::open(root)?;
    if let Some(label) = label {
        ensure!(
            !label.trim().is_empty() && !label.contains(['\r', '\n']),
            "来源名称须为单行非空文本"
        );
    }
    ensure!(
        io::stdout().is_terminal(),
        "请在交互终端运行 pair，避免保存登录二维码"
    );
    let login = scan(&AtomicBool::new(false), |qr| {
        println!(
            "请用未接入生产的独立测试微信扫码并确认。请勿使用生产微信账号。\n{}",
            qr_text(qr)
        );
    })?;
    let id = draft.provision(login, label)?;
    println!(
        "已接入试验账号 · {}\niLink 入口 ID · {id}\n尚未开始监听。",
        root.join("trial.yaml").display()
    );
    Ok(())
}

fn check_active(cancelled: &AtomicBool) -> Result<()> {
    ensure!(!cancelled.load(Ordering::Acquire), "已取消扫码");
    Ok(())
}

fn scan(cancelled: &AtomicBool, on_qr: impl FnOnce(&QrCode)) -> Result<Login> {
    check_active(cancelled)?;
    let agent: Agent = Agent::config_builder()
        .timeout_recv_response(Some(Duration::from_secs(40)))
        .timeout_global(Some(Duration::from_secs(45)))
        .max_redirects(0)
        .build()
        .into();
    let qr = request(&agent, "get_bot_qrcode", "bot_type", "3")?;
    let id = qr["qrcode"]
        .as_str()
        .filter(|s| !s.is_empty())
        .context("未收到 iLink 扫码标识")?;
    let content = qr["qrcode_img_content"]
        .as_str()
        .filter(|s| !s.is_empty())
        .context("iLink 未返回二维码内容")?;
    check_active(cancelled)?;
    on_qr(&QrCode::new(content.as_bytes()).context("无法生成 iLink 二维码")?);
    loop {
        check_active(cancelled)?;
        let status = request(&agent, "get_qrcode_status", "qrcode", id)?;
        check_active(cancelled)?;
        if let Some(login) = check_response(status)? {
            return Ok(login);
        }
        sleep(Duration::from_secs(1));
    }
}

/// Blocking panel login. The panel adds the returned source ID to its draft.
/// `allow` checks that identity before any synchronization or credential changes.
pub fn scan_ilink(
    state_dir: &Path,
    on_qr: impl FnOnce(Vec<u8>),
    cancelled: &AtomicBool,
    allow: impl FnOnce(&str) -> Result<()>,
) -> Result<String> {
    let login = scan(cancelled, |qr| on_qr(qr_bitmap(qr)))?;
    store_scan(state_dir, login, cancelled, allow, Client::initial_cursor)
}

fn store_scan(
    state_dir: &Path,
    login: Login,
    cancelled: &AtomicBool,
    allow: impl FnOnce(&str) -> Result<()>,
    initial_cursor: impl FnOnce(&Client) -> Result<String>,
) -> Result<String> {
    check_active(cancelled)?;
    login.validate_remote()?;
    let account = ilink::account_id(&login.ilink_bot_id);
    let id = format!("ilink:{account}:{}", login.ilink_user_id);
    ensure!(!id.contains(char::is_whitespace), "iLink 入口 ID 无效");
    allow(&id)?;
    let accounts = state_dir.join("ilink/accounts");
    let dir = accounts.join(&account);
    let existing = dir.try_exists()?;
    if dir.join("login.dpapi").try_exists()? {
        let old = ilink::load_login(&dir)?;
        ensure!(
            old.ilink_bot_id == login.ilink_bot_id && old.ilink_user_id == login.ilink_user_id,
            "扫码身份与已接入账号不符，已保留原登录"
        );
    }
    let progress = dir.join("cursor.json");
    let has_cursor = || -> Result<bool> {
        if !progress.try_exists()? {
            return Ok(false);
        }
        let saved: Value = serde_json::from_slice(&fs::read(&progress)?)?;
        ensure!(
            saved["bot_id"] == login.ilink_bot_id,
            "iLink 读取进度与账号不符"
        );
        let cursor = saved["cursor"].as_str().context("iLink 读取进度格式错误")?;
        Ok(!cursor.is_empty())
    };

    // Stage a new account on the same volume and publish only after synchronization.
    let staged = tempfile::tempdir_in(state_dir)?;
    let first_sync = !has_cursor()?;
    if first_sync {
        let client = Client::new(&account, login.clone(), staged.path())?;
        let cursor = initial_cursor(&client)?;
        check_active(cancelled)?;
        fs::write(
            staged.path().join("cursor.json"),
            serde_json::to_vec(&json!({"bot_id":login.ilink_bot_id, "cursor":cursor}))?,
        )?;
    }
    ilink::save_login(staged.path(), &login)?;
    check_active(cancelled)?;
    if existing {
        // A running listener owns its cursor. Re-login changes only the credentials.
        if first_sync {
            ensure!(!has_cursor()?, "同步期间 iLink 进度已变更，已保留原进度");
            fs::rename(staged.path().join("cursor.json"), progress)?;
        }
        fs::rename(staged.path().join("login.dpapi"), dir.join("login.dpapi"))?;
    } else {
        fs::create_dir_all(accounts)?;
        fs::rename(staged.path(), dir)?;
    }
    Ok(id)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn confirmed() -> Value {
        json!({"status":"confirmed","bot_token":"dummy-not-a-real-token","ilink_bot_id":"bot-fixture","ilink_user_id":"sample-peer"})
    }

    #[test]
    fn panel_qr_has_four_white_modules_and_correct_pixel_order() -> Result<()> {
        let qr = QrCode::new("synthetic-panel-test")?;
        let image = qr_bitmap(&qr);
        let size = imagesize::blob_size(&image)?;
        let side = (qr.width() + 8) * 8;
        assert_eq!((size.width, size.height), (side, side));
        for y in 0..side {
            for x in 0..side {
                let start = 54 + 3 * ((side - y - 1) * side + x);
                let inner = 32..side - 32;
                let black = inner.contains(&x)
                    && inner.contains(&y)
                    && qr[(x / 8 - 4, y / 8 - 4)] == Color::Dark;
                assert_eq!(&image[start..start + 3], &[if black { 0 } else { 255 }; 3]);
            }
        }
        Ok(())
    }

    #[test]
    fn cancelled_or_failed_scan_does_not_publish_an_account() -> Result<()> {
        let state = tempfile::tempdir()?;
        let cancelled = AtomicBool::new(true);
        assert!(
            scan_ilink(
                state.path(),
                |_| panic!("cancelled"),
                &cancelled,
                |_| Ok(())
            )
            .is_err()
        );
        let login = check_response(confirmed())?.unwrap();
        cancelled.store(false, Ordering::Release);
        assert!(
            store_scan(
                state.path(),
                login.clone(),
                &cancelled,
                |_| Ok(()),
                |_| bail!("no cursor")
            )
            .is_err()
        );
        assert!(
            store_scan(
                state.path(),
                login,
                &cancelled,
                |_| Ok(()),
                |_| {
                    cancelled.store(true, Ordering::Release);
                    Ok("not-committed".into())
                }
            )
            .is_err()
        );
        assert_eq!(fs::read_dir(state.path())?.count(), 0);
        Ok(())
    }

    #[test]
    #[cfg(windows)]
    fn disallowed_scan_preserves_existing_login_and_skips_sync() -> Result<()> {
        let state = tempfile::tempdir()?;
        let mut login = check_response(confirmed())?.unwrap();
        let account = ilink::account_id(&login.ilink_bot_id);
        let dir = state.path().join("ilink/accounts").join(&account);
        ilink::save_login(&dir, &login)?;
        let encrypted = fs::read(dir.join("login.dpapi"))?;
        login.bot_token = "unwanted-replacement".into();
        let err = store_scan(
            state.path(),
            login,
            &AtomicBool::new(false),
            |id| {
                assert_eq!(id, format!("ilink:{account}:sample-peer"));
                bail!("wrong selected account")
            },
            |_| panic!("must not sync"),
        )
        .unwrap_err();
        assert_eq!(err.to_string(), "wrong selected account");
        assert_eq!(fs::read(dir.join("login.dpapi"))?, encrypted);
        assert!(!dir.join("cursor.json").exists());
        Ok(())
    }

    #[test]
    #[cfg(windows)]
    fn scan_cannot_overwrite_a_cursor_that_advanced_during_sync() -> Result<()> {
        let state = tempfile::tempdir()?;
        let login = check_response(confirmed())?.unwrap();
        let dir = state
            .path()
            .join("ilink/accounts")
            .join(ilink::account_id(&login.ilink_bot_id));
        ilink::save_login(&dir, &login)?;
        let encrypted = fs::read(dir.join("login.dpapi"))?;
        let progress = dir.join("cursor.json");
        let advanced = json!({"bot_id":login.ilink_bot_id,"cursor":"newer"}).to_string();
        let result = store_scan(
            state.path(),
            login,
            &AtomicBool::new(false),
            |_| Ok(()),
            |_| {
                fs::write(&progress, &advanced)?;
                Ok("older".into())
            },
        );
        assert!(result.is_err());
        assert_eq!(fs::read_to_string(progress)?, advanced);
        assert_eq!(fs::read(dir.join("login.dpapi"))?, encrypted);
        Ok(())
    }

    #[test]
    #[cfg(windows)]
    fn panel_scan_passes_preflight_and_relogin_preserves_progress() -> Result<()> {
        let root = tempfile::tempdir()?;
        let state = root.path().join("state");
        fs::create_dir(&state)?;
        let cancelled = AtomicBool::new(false);
        let mut login = check_response(confirmed())?.unwrap();
        let account = ilink::account_id(&login.ilink_bot_id);
        let id = store_scan(
            &state,
            login.clone(),
            &cancelled,
            |_| Ok(()),
            |_| Ok("first".into()),
        )?;
        assert_eq!(id, format!("ilink:{account}:sample-peer"));
        let dir = state.join("ilink/accounts").join(&account);
        let progress = dir.join("cursor.json");
        let mut saved: Value = serde_json::from_slice(&fs::read(&progress)?)?;
        assert_eq!(saved["cursor"], "first");
        let config = root.path().join("bridge.yaml");
        let templates = root.path().join("templates.yaml");
        fs::write(
            &config,
            serde_yaml_ng::to_string(&json!({
                "state_dir":"state", "working_directory":".",
                "backend":"codex",
                "contacts": [{
                    "id": "person-test", "name": "测试", "kind": "person",
                    "channels": [{ "id": id, "platform": "ilink" }]
                }]
            }))?,
        )?;
        fs::write(&templates, crate::templates::Catalog::global().export_flat_yaml())?;
        fs::write(
            state.join("sessions.json"),
            r#"{"backend":"codex","sessions":{}}"#,
        )?;
        crate::trial::Trial::preflight(&config, &templates)?;

        saved["cursor"] = json!("advanced");
        let bytes = serde_json::to_vec(&saved)?;
        fs::write(&progress, &bytes)?;
        login.bot_token = "another-fake-token".into();
        let refresh = |value| {
            store_scan(
                &state,
                value,
                &cancelled,
                |_| Ok(()),
                |_| panic!("must not poll again"),
            )
        };
        assert_eq!(refresh(login.clone())?, id);
        assert_eq!(ilink::load_login(&dir)?.bot_token, login.bot_token);
        let encrypted = fs::read(dir.join("login.dpapi"))?;
        login.ilink_user_id = "another-peer".into();
        assert!(refresh(login).is_err());
        assert_eq!(fs::read(dir.join("login.dpapi"))?, encrypted);
        assert_eq!(fs::read(progress)?, bytes);
        crate::trial::Trial::preflight(&config, &templates)
    }

    #[test]
    fn pairing_only_accepts_success_with_a_verified_service_address() {
        for status in ["wait", "scaned"] {
            assert!(check_response(json!({"status":status})).unwrap().is_none());
        }
        assert!(check_response(json!({"status":"expired"})).is_err());
        let mut reply = confirmed();
        reply["ret"] = json!(-1);
        assert!(check_response(reply).is_err());
        let mut reply = confirmed();
        reply["baseurl"] = json!("https://ilinkai.weixin.qq.com.example.invalid");
        assert!(check_response(reply).is_err());
        assert!(!qr_text(&QrCode::new("test-only").unwrap()).contains("test-only"));
    }

    #[test]
    #[cfg(windows)]
    fn scan_creates_an_isolated_trial_without_starting_it() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let root = dir.path().join("独立试验");
        let login = check_response(confirmed())?.unwrap();
        Draft::open(&root)?.provision(login.clone(), None)?;
        let path = root.join("trial.yaml");
        let file = fs::read_to_string(&path)?;
        assert!(!file.contains(&login.bot_token));
        let cfg = Config::load(&path)?;
        assert_eq!(cfg.all_channels().count(), 1);
        assert!(cfg.working_directory.is_dir());
        assert!(!cfg.state_dir.join("sessions.json").exists());
        assert!(Draft::open(&root)?.provision(login, None).is_err());
        assert_eq!(file, fs::read_to_string(&path)?);
        let _preview = crate::trial::Trial::open(&path, None)?;
        Ok(())
    }

    #[test]
    #[cfg(windows)]
    fn next_scan_keeps_the_first_login_cursor_and_trial_settings() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let root = dir.path().join("trial");
        let path = root.join("trial.yaml");
        let mut login = check_response(confirmed())?.unwrap();
        let first = Draft::open(&root)?.provision(login.clone(), Some("甲"))?;
        let accounts = root.join("state/ilink/accounts");
        let original = accounts.join(ilink::account_id(&login.ilink_bot_id));
        let encrypted = fs::read(original.join("login.dpapi"))?;
        fs::write(original.join("cursor.json"), "{}")?;
        let mut cfg = Config::parse_raw(&fs::read_to_string(&path)?)?;
        cfg.wechat.group_prefix = "/custom".into();
        fs::write(&path, serde_yaml_ng::to_string(&cfg)?)?;

        login.ilink_bot_id = "second-test-bot".into();
        login.ilink_user_id = "second-test-peer".into();
        let second = Draft::open(&root)?.provision(login.clone(), None)?;
        assert_ne!(first, second);
        let cfg = Config::load(&path)?;
        assert_eq!(cfg.all_channels().count(), 2);
        assert_eq!(cfg.channel(&first).unwrap().0.name, "甲");
        assert_eq!(cfg.channel(&second).unwrap().0.name, "测试2");
        assert_eq!(cfg.wechat.group_prefix, "/custom");
        assert_eq!(fs::read(original.join("login.dpapi"))?, encrypted);
        assert_eq!(fs::read_to_string(original.join("cursor.json"))?, "{}");
        let second_dir = accounts.join(ilink::account_id(&login.ilink_bot_id));
        assert_eq!(
            ilink::load_login(&second_dir)?.ilink_user_id,
            login.ilink_user_id
        );
        let saved = fs::read_to_string(&path)?;
        login.ilink_user_id = "not-the-same-peer".into();
        assert!(
            Draft::open(&root)?
                .provision(login.clone(), Some("重复"))
                .is_err()
        );
        assert_eq!(fs::read_to_string(&path)?, saved);
        assert!(!saved.contains(&login.bot_token));
        Ok(())
    }

    fn local_trial() -> Result<tempfile::TempDir> {
        let root = tempfile::tempdir()?;
        fs::create_dir(root.path().join("workspace"))?;
        fs::create_dir_all(root.path().join("state/ilink/accounts"))?;
        fs::write(
            root.path().join("trial.yaml"),
            r#"state_dir: state
working_directory: workspace
contacts:
  - id: person-a
    name: 甲
    kind: person
    channels:
      - { id: "ilink:a:peer", platform: ilink }
  - id: person-b
    name: 乙
    kind: person
    channels:
      - { id: "ilink:b:peer", platform: ilink }
"#,
        )?;
        Ok(root)
    }

    #[test]
    fn personal_materials_and_group_replies_use_the_selected_ilink() -> Result<()> {
        let dir = local_trial()?;
        let root = dir.path();
        let path = root.join("trial.yaml");
        bind_wechat(root, "wxid_bot_mock", "wxid_a", "ilink:a:peer", Some("甲"))?;
        bind_wechat(root, "wxid_bot_mock", "123@chatroom", "ilink:b:peer", None)?;
        let cfg = Config::load(&path)?;
        assert_eq!(cfg.wechat.account, "wxid_bot_mock");
        assert_eq!(cfg.all_channels().count(), 4);
        assert_eq!(cfg.channel("wxid_a").unwrap().1.platform, Platform::WeChat);
        let personal = cfg.route("wxid_a", "wxid_a", false)?;
        assert_eq!(personal.session_id, "ilink:a:peer");
        assert_eq!(personal.reply_to, "");
        let group = cfg.route("123@chatroom", "wxid_a", true)?;
        assert_eq!(group.session_id, "123@chatroom");
        assert_eq!(group.reply_to, "ilink:b:peer");
        let saved = fs::read_to_string(&path)?;
        for (account, id, target) in [
            ("wxid_bot_mock", "wxid_a", "ilink:b:peer"),
            ("wxid_bot_mock", "wxid_b", "ilink:missing:peer"),
            ("wxid_other", "wxid_b", "ilink:b:peer"),
            ("wxid_bot_mock", "wecom:fake", "ilink:b:peer"),
            ("wxid_bot_mock", "222@chatroom", "wxid_a"),
        ] {
            assert!(bind_wechat(root, account, id, target, None).is_err());
            assert_eq!(fs::read_to_string(&path)?, saved);
        }
        Ok(())
    }

    #[test]
    fn running_trial_and_unrelated_configuration_cannot_be_modified() -> Result<()> {
        let dir = local_trial()?;
        let root = dir.path();
        let path = root.join("trial.yaml");
        let saved = fs::read_to_string(&path)?;
        let lock = lock_trial(root)?;
        assert!(Draft::open(root).is_err());
        assert!(bind_wechat(root, "wxid_bot", "wxid_a", "ilink:a:peer", None).is_err());
        assert_eq!(fs::read_to_string(&path)?, saved);
        drop(lock);
        assert!(Draft::open(root).is_ok());
        let other = saved.replace("state_dir: state", "state_dir: ../other");
        fs::write(&path, &other)?;
        assert!(Draft::open(root).is_err());
        assert_eq!(fs::read_to_string(&path)?, other);
        Ok(())
    }

    #[test]
    #[cfg(windows)]
    fn external_edit_while_waiting_for_confirmation_keeps_no_partial_account() -> Result<()> {
        let dir = local_trial()?;
        let root = dir.path();
        let path = root.join("trial.yaml");
        let draft = Draft::open(root)?;
        let changed = format!("{}# Updated\n", fs::read_to_string(&path)?);
        fs::write(&path, &changed)?;
        let login = check_response(confirmed())?.unwrap();
        assert!(draft.provision(login, None).is_err());
        assert_eq!(fs::read_to_string(&path)?, changed);
        assert_eq!(fs::read_dir(root.join("state/ilink/accounts"))?.count(), 0);
        assert!(!root.join("trial.yaml.tmp").exists());
        Ok(())
    }
}
