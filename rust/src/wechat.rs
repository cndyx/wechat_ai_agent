//! Read-only personal WeChat adapter. One child owns the SDK and its watermark.
//! Read on the channel worker, never on the model or UI thread.
use crate::{
    channels::{self, Media},
    config::{Config, SourceKind},
    message::{Message, MessageItem},
};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    io::{BufRead, BufReader, Write},
    path::Path,
    process::{Child, Command, Stdio},
    sync::mpsc::{self, Receiver, TryRecvError},
    time::Duration,
};

pub struct Listener {
    child: Child,
    events: Receiver<Result<Message>>,
    requests: Option<mpsc::SyncSender<Vec<String>>>,
    updates: Receiver<Updates>,
    refreshing: bool,
}

type Updates = BTreeMap<String, MessageItem>;

#[derive(Deserialize)]
struct Event {
    event: String,
    #[serde(default)]
    raw: Value,
    #[serde(default)]
    media: Media,
    #[serde(default)]
    updates: Updates,
}

fn next_message(
    reader: &mut impl BufRead,
    account: &str,
    sources: &[String],
    replies: &mpsc::Sender<Updates>,
) -> Result<Message> {
    let mut line = String::new();
    loop {
        line.clear();
        ensure!(reader.read_line(&mut line)? > 0, "个人微信监听进程已退出");
        let event: Event = serde_json::from_str(&line).context("个人微信监听输出格式错误")?;
        match event.event.as_str() {
            "wechat" => {
                if let Some(msg) = channels::wechat(&event.raw, account, &event.media)?
                    && sources.contains(&msg.source_id)
                {
                    return Ok(msg);
                }
            }
            "refreshed" => replies.send(event.updates).context("微信刷新通道已关闭")?,
            _ => anyhow::bail!("未知的个人微信监听事件"),
        }
    }
}

impl Listener {
    /// An iLink-only configuration does not need a Python interpreter.
    pub fn start(python: &Path, script: &Path, cfg: &Config) -> Result<Option<Self>> {
        let mut selected = cfg
            .sources
            .iter()
            .filter(|s| matches!(s.kind(), SourceKind::Personal | SourceKind::WeChatGroup))
            .peekable();
        let Some(source) = selected.peek() else {
            return Ok(None);
        };
        let account = cfg.channel(source).id.to_owned();
        let sources: Vec<_> = selected.map(|s| s.id.clone()).collect();
        let settings = json!({
            "account":account, "state_dir":std::path::absolute(&cfg.state_dir)?, "sources":sources
        });
        let mut cmd = Command::new(python);
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000);
        }
        let mut child = cmd
            .args(["-B", "-X", "utf8", "-u"])
            .arg(script)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .context("无法启动个人微信监听进程")?;
        let mut reader = BufReader::new(child.stdout.take().unwrap());
        let (sender, events) = mpsc::channel();
        let (requests, commands) = mpsc::sync_channel::<Vec<String>>(1);
        let (replies, updates) = mpsc::channel();
        let mut input = child.stdin.take().unwrap();
        let listener = Self {
            child,
            events,
            requests: Some(requests),
            updates,
            refreshing: false,
        };
        writeln!(input, "{settings}").context("发送个人微信监听配置失败")?;
        // A stuck SDK may stop reading stdin. Never block a channel on a full pipe.
        std::thread::spawn(move || {
            for ids in commands {
                if writeln!(input, "{}", json!({"refresh":ids})).is_err() {
                    break;
                }
            }
        });
        std::thread::spawn(move || {
            loop {
                let next = next_message(&mut reader, &account, &sources, &replies);
                let closed = next.is_err();
                if sender.send(next).is_err() || closed {
                    break;
                }
            }
        });
        Ok(Some(listener))
    }

    /// None means the listener is idle. A disconnected SDK is an error.
    pub fn try_recv(&self) -> Result<Option<Message>> {
        match self.events.try_recv() {
            Ok(event) => event.map(Some),
            Err(TryRecvError::Empty) => Ok(None),
            Err(TryRecvError::Disconnected) => anyhow::bail!("个人微信监听进程已退出"),
        }
    }

    /// Recheck only this batch. Late replies must not be applied to another batch.
    pub fn refresh(&mut self, messages: &mut [&mut Message]) -> Result<()> {
        if self.refreshing {
            match self.updates.try_recv() {
                Ok(_) => self.refreshing = false,
                Err(TryRecvError::Empty) => return Ok(()),
                Err(TryRecvError::Disconnected) => anyhow::bail!("个人微信监听进程已退出"),
            }
        }
        let candidates: Vec<_> = messages
            .iter_mut()
            .filter(|m| match m.items.as_slice() {
                [MessageItem::Image { quality, .. }] => quality != "原图",
                [MessageItem::Unavailable { kind, .. }] => kind == "图片",
                [MessageItem::WechatFile { pending, .. }] => *pending,
                _ => false,
            })
            .collect();
        if candidates.is_empty() {
            return Ok(());
        }
        let ids = candidates.iter().map(|m| m.id.clone()).collect();
        self.requests
            .as_ref()
            .unwrap()
            .try_send(ids)
            .context("个人微信刷新请求未送达")?;
        self.refreshing = true;
        let mut updates = match self.updates.recv_timeout(Duration::from_millis(400)) {
            Ok(items) => items,
            Err(mpsc::RecvTimeoutError::Timeout) => return Ok(()),
            Err(mpsc::RecvTimeoutError::Disconnected) => anyhow::bail!("个人微信监听进程已退出"),
        };
        self.refreshing = false;
        for msg in candidates {
            if let Some(item) = updates.remove(&msg.id) {
                msg.items[0] = item;
            }
        }
        Ok(())
    }
}

impl Drop for Listener {
    fn drop(&mut self) {
        // EOF asks the SDK to stop and flush the watermark.
        drop(self.requests.take());
        for _ in 0..40 {
            if let Ok(Some(_)) = self.child.try_wait() {
                return;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
