use anyhow::{Context, Result, bail, ensure};
use bridge::{
    channels::{self, Media},
    codex_client,
    config::Config,
    message::Message,
    prompt,
    service::{Effect, Service},
    session::SteerResult,
    state::{self, State},
    templates::Catalog,
    trial::Trial,
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    env,
    fs::File,
    io::{self, BufRead, BufReader, Write},
    path::{Path, PathBuf},
    time::Duration,
};

const USAGE: &str = "Bridge 2.0 · 本机开发预览
  bridge --config FILE [--templates YAML] check
  bridge --config FILE --templates YAML preflight
  bridge --config FILE --templates YAML takeover --codex CODEX.exe --wechat PYTHON SCRIPT
  bridge --config FILE [--templates YAML] preview SOURCE
  bridge --config FILE [--templates YAML] replay TRACE.jsonl
  bridge pair DIR [LABEL]
  bridge bind-wechat DIR WECHAT_ACCOUNT WXID_OR_CHATROOM ILINK_SOURCE_ID [LABEL]
  bridge --config DIR/trial.yaml [--templates YAML] trial --codex CODEX.exe [--wechat PYTHON SCRIPT] [--once]
  bridge probe CODEX.exe
  bridge defaults
check、preview 和 replay 只读文件，不连接聊天平台与模型，不更新生产状态。
pair 逐一接入专用 iLink 测试账号。bind-wechat 登记个人微信小号目录名和私聊或群聊来源。
trial 支持多账号、文件和图片。--wechat 显式启用只读监听。--once 各账号处理首批有效来信后退出。
probe 只启动一个独立的 Codex CLI 子进程读取模型列表。";

#[derive(Deserialize)]
struct Entry {
    #[serde(default)]
    now: u64,
    #[serde(default)]
    media: Media,
    #[serde(flatten)]
    event: Event,
}

#[derive(Deserialize)]
#[serde(tag = "event", rename_all = "snake_case")]
enum Event {
    Ilink {
        account: String,
        raw: Value,
    },
    Wechat {
        raw: Value,
    },
    Wecom {
        raw: Value,
    },
    Message {
        message: Message,
    },
    Welcome {
        source_id: String,
    },
    Tick,
    Progress {
        source_id: String,
        run_id: u64,
        text: String,
    },
    Failed {
        source_id: String,
        run_id: u64,
        reason: String,
    },
    Completed {
        source_id: String,
        run_id: u64,
        native_id: String,
        text: String,
    },
    Steered {
        source_id: String,
        run_id: u64,
        status: String,
    },
    Virtual {
        id: String,
        native_id: String,
        text: String,
    },
}

fn replay_step(service: &mut Service, entry: Entry) -> Result<Vec<Effect>> {
    let msg = match entry.event {
        Event::Ilink { account, raw } => {
            let bot = service
                .state
                .bot_ids
                .get(&account)
                .map(String::as_str)
                .unwrap_or_default();
            let refs = state::references(&service.config, &account)?;
            Some(channels::ilink(&account, bot, &raw, &refs, &entry.media)?)
        }
        Event::Wechat { raw } => {
            let account = service.config.state_account();
            channels::wechat(&raw, account, &entry.media)?
        }
        Event::Wecom { raw } => channels::wecom(&raw, &entry.media)?,
        Event::Message { message } => Some(message),
        Event::Welcome { source_id } => return service.welcome(&source_id),
        Event::Tick => return service.tick(entry.now),
        Event::Progress {
            source_id,
            run_id,
            text,
        } => return service.progress(&source_id, run_id, &text),
        Event::Failed {
            source_id,
            run_id,
            reason,
        } => return service.failed(&source_id, run_id, &reason),
        Event::Completed {
            source_id,
            run_id,
            native_id,
            text,
        } => return service.complete(&source_id, run_id, &native_id, &text),
        Event::Steered {
            source_id,
            run_id,
            status,
        } => {
            let result = match status.as_str() {
                "accepted" => SteerResult::Accepted,
                "declined" => SteerResult::Declined,
                "unknown" => SteerResult::Unknown,
                _ => bail!("未知追加结果"),
            };
            return service.steered(&source_id, run_id, result);
        }
        Event::Virtual { id, native_id, text } => {
            return Ok(vec![Effect::Deliver {
                plan: service.virtual_plan(&id, &native_id, &text)?,
            }]);
        }
    };
    match msg {
        Some(message) => service.ingest(message, entry.now),
        None => Ok(vec![]),
    }
}

fn replay(service: &mut Service, trace: &str) -> Result<()> {
    let file = BufReader::new(File::open(trace).context("无法读取回放样本")?);
    let mut out = io::stdout().lock();
    let mut last = 0;
    for (i, line) in file.lines().enumerate() {
        let line = line?;
        let row = line.trim_start_matches('\u{feff}').trim();
        if row.is_empty() {
            continue;
        }
        let entry: Entry =
            serde_json::from_str(row).with_context(|| format!("第 {} 行格式错误", i + 1))?;
        let now = entry.now;
        ensure!(now >= last, "第 {} 行时间倒退", i + 1);
        last = now;
        let effects =
            replay_step(service, entry).with_context(|| format!("第 {} 行事件处理失败", i + 1))?;
        writeln!(out, "{}", json!({"line":i+1,"now":now,"effects":effects}))?;
    }
    Ok(())
}

fn main() -> Result<()> {
    let mut args = env::args().skip(1);
    let (mut config, mut templates) = (None, None);
    let mut rest = vec![];
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--config" => config = Some(PathBuf::from(args.next().context("缺少配置路径")?)),
            "--templates" => templates = Some(PathBuf::from(args.next().context("缺少模板路径")?)),
            _ => rest.push(arg),
        }
    }
    let rest: Vec<_> = rest.iter().map(String::as_str).collect();
    match rest.as_slice() {
        [] | ["--help"] | ["help"] => println!("{USAGE}"),
        ["--version"] => println!("Bridge {}", env!("CARGO_PKG_VERSION")),
        ["defaults"] => print!("{}", Catalog::global().export_flat_yaml()),
        ["pair", dir] | ["pair", dir, _] => {
            bridge::pair::pair(Path::new(dir), rest.get(2).copied())?
        }
        ["bind-wechat", dir, account, source, target]
        | ["bind-wechat", dir, account, source, target, _] => {
            bridge::pair::bind_wechat(
                Path::new(dir),
                account,
                source,
                target,
                rest.get(5).copied(),
            )?;
            println!("已登记个人微信来源，使用 --wechat 启用只读监听。");
        }
        ["preflight"] => Trial::preflight(
            &config.context("请提供 --config FILE")?,
            &templates.context("请提供 --templates YAML")?,
        )?,
        [
            "takeover",
            "--codex",
            executable,
            "--wechat",
            python,
            script,
        ] => {
            let mut relay = Trial::takeover(
                &config.context("请提供 --config FILE")?,
                &templates.context("请提供 --templates YAML")?,
            )?;
            relay.enable_wechat(Path::new(python), Path::new(script))?;
            relay.start(Path::new(executable), false)?;
        }
        ["trial", "--codex", executable, options @ ..] => {
            let file = config.context("请提供 --config DIR/trial.yaml")?;
            let mut trial = Trial::open(&file, templates.as_deref())?;
            match options.strip_suffix(&["--once"]).unwrap_or(options) {
                [] => {}
                ["--wechat", python, script] => {
                    trial.enable_wechat(Path::new(python), Path::new(script))?
                }
                _ => bail!("{USAGE}"),
            }
            trial.start(Path::new(executable), options.last() == Some(&"--once"))?;
        }
        ["probe", executable] => {
            let info = codex_client::probe_info(Path::new(executable), Duration::from_secs(15))?;
            println!("{}", serde_json::to_string(&info)?);
        }
        ["check"] | ["preview", _] | ["replay", _] => {
            let config = Config::load_with_templates(
                config.context("请提供 --config FILE")?,
                templates.as_deref(),
            )?;
            let state = State::load(&config)?;
            let mut service = Service::new(config, state)?;
            match rest.as_slice() {
                ["check"] => {
                    for (_, ch) in service.config.all_channels() {
                        prompt::build_base_instructions(
                            &service.config,
                            &ch.id,
                            &service.templates,
                        )?;
                    }
                    for vc in &service.config.virtual_channels {
                        if vc.session.enabled {
                            prompt::build_base_instructions(
                                &service.config,
                                &vc.id,
                                &service.templates,
                            )?;
                        }
                    }
                    let count = service.config.all_channels().count()
                        + service
                            .config
                            .virtual_channels
                            .iter()
                            .filter(|vc| vc.session.enabled)
                            .count();
                    println!(
                        "{}",
                        json!({
                            "backend":service.config.backend,"sources":count,
                            "bindings":service.state.bindings.len(),"cursors":service.state.cursors.len(),
                            "templates":service.templates.len()
                        })
                    );
                }
                ["preview", channel_id] => {
                    ensure!(
                        service.config.virtual_channel(channel_id).is_some()
                            || service.config.channel(channel_id).is_some(),
                        "没有该消息入口"
                    );
                    println!(
                        "{}",
                        prompt::build_base_instructions(
                            &service.config,
                            channel_id,
                            &service.templates
                        )?
                    );
                }
                ["replay", trace] => replay(&mut service, trace)?,
                _ => unreachable!(),
            }
        }
        _ => bail!("{USAGE}"),
    }
    Ok(())
}
