use anyhow::{Context, Result, bail, ensure};
use bridge::{
    backend,
    channels::{self, Media},
    config::Config,
    message::Message,
    prompt,
    runner::{self, RunOptions, Runner},
    scheduler::{self, ControlRequest},
    service::{Effect, Service},
    session::SteerResult,
    state::{self, State},
    templates::Catalog,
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

const USAGE: &str = "Bridge 2.0
  bridge --config FILE [--templates YAML] check
  bridge --config FILE [--templates YAML] preflight
  bridge --config FILE [--templates YAML] run --backend-bin EXE [--wechat PYTHON SCRIPT] [--sandbox-workspace] [--once]
  bridge --config FILE [--templates YAML] trigger VIRTUAL_ID [--backend-bin EXE] [--reason TEXT]
  bridge --config FILE [--templates YAML] reset SESSION_ID
  bridge --config FILE [--templates YAML] reload
  bridge --config FILE [--templates YAML] preview CHANNEL_ID
  bridge --config FILE [--templates YAML] replay TRACE.jsonl
  bridge pair DIR [LABEL]
  bridge bind-wechat DIR WECHAT_ACCOUNT WXID_OR_CHATROOM ILINK_SOURCE_ID [LABEL]
  bridge probe [--backend codex|opencode] EXE
  bridge defaults
说明：
- check、preflight、preview、replay 只读文件，不连接聊天平台与模型，不修改运行状态。
- run 为主线正式运行时，支持 Codex 与 OpenCode 双后端、iLink 多账号、个人微信只读监听及虚拟会话调度。
  兼容 --codex EXE / --opencode EXE 作为 --backend-bin EXE 的别名。
- trigger 在服务运行时写入控制队列由主循环立即执行；服务未运行时传入 --backend-bin 可离线单次执行。
- pair 首次生成 bridge.yaml、state 与 workspace，后续追加 iLink 账号。";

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

fn run_command(
    config: PathBuf,
    templates: Option<PathBuf>,
    options: &[&str],
) -> Result<()> {
    let mut backend_bin: Option<PathBuf> = None;
    let mut wechat: Option<(PathBuf, PathBuf)> = None;
    let mut opts = RunOptions {
        stop_dir: config.parent().map(Path::to_path_buf),
        ..Default::default()
    };
    let mut i = 0;
    while i < options.len() {
        match options[i] {
            "--backend-bin" | "--codex" | "--opencode" => {
                let exe = options.get(i + 1).context("缺少模型后端可执行文件路径")?;
                backend_bin = Some(PathBuf::from(exe));
                i += 2;
            }
            "--wechat" => {
                let python = options.get(i + 1).context("缺少 Python 解释器路径")?;
                let script = options.get(i + 2).context("缺少微信监听脚本路径")?;
                wechat = Some((PathBuf::from(python), PathBuf::from(script)));
                i += 3;
            }
            "--sandbox-workspace" => {
                opts.sandbox_workspace = true;
                i += 1;
            }
            "--once" => {
                opts.once = true;
                i += 1;
            }
            other => bail!("未知运行参数 · {other}\n{USAGE}"),
        }
    }
    let executable = backend_bin.context("请提供 --backend-bin EXE（或 --codex / --opencode EXE）")?;
    let mut runner = Runner::open(&config, templates.as_deref())?;
    if let Some((python, script)) = wechat {
        runner.enable_wechat(&python, &script)?;
    }
    runner.start(&executable, opts)
}

fn trigger_command(
    config: PathBuf,
    templates: Option<PathBuf>,
    virtual_id: &str,
    options: &[&str],
) -> Result<()> {
    let mut backend_bin: Option<PathBuf> = None;
    let mut reason = String::from("命令行手动触发");
    let mut i = 0;
    while i < options.len() {
        match options[i] {
            "--backend-bin" | "--codex" | "--opencode" => {
                let exe = options.get(i + 1).context("缺少模型后端可执行文件路径")?;
                backend_bin = Some(PathBuf::from(exe));
                i += 2;
            }
            "--reason" => {
                reason = (*options.get(i + 1).context("缺少 --reason 参数")?).to_owned();
                i += 2;
            }
            other => bail!("未知 trigger 参数 · {other}\n{USAGE}"),
        }
    }
    let cfg = Config::load_with_templates(&config, templates.as_deref())?;
    let vc = cfg
        .virtual_channel(virtual_id)
        .with_context(|| format!("未找到虚拟会话 · {virtual_id}"))?;
    ensure!(vc.session.enabled, "虚拟会话 {} 已停用，请先启用", vc.name);

    if runner::is_state_locked(&cfg.state_dir) {
        scheduler::enqueue_control(
            &cfg.state_dir,
            &ControlRequest::TriggerVirtual {
                id: virtual_id.into(),
                reason,
            },
        )?;
        println!("已向运行中的 Bridge 2.0 提交虚拟会话触发请求 · {virtual_id}");
        return Ok(());
    }

    let executable = backend_bin.context(
        "当前没有运行中的 Bridge 2.0 服务；离线单次执行请传入 --backend-bin EXE",
    )?;
    let runner = Runner::open(&config, templates.as_deref())?;
    runner.start(
        &executable,
        RunOptions {
            once: true,
            virtual_only: true,
            initial_virtual: vec![(virtual_id.into(), reason)],
            stop_dir: config.parent().map(Path::to_path_buf),
            ..Default::default()
        },
    )
}

fn reset_command(config: PathBuf, templates: Option<PathBuf>, session_id: &str) -> Result<()> {
    let cfg = Config::load_with_templates(&config, templates.as_deref())?;
    ensure!(
        cfg.channel(session_id).is_some() || cfg.virtual_channel(session_id).is_some(),
        "未找到会话入口 · {session_id}"
    );
    scheduler::enqueue_control(
        &cfg.state_dir,
        &ControlRequest::ResetSession {
            id: session_id.into(),
        },
    )?;
    println!("已提交会话重置请求 · {session_id}");
    Ok(())
}

fn reload_command(config: PathBuf, templates: Option<PathBuf>) -> Result<()> {
    let report = Runner::preflight(&config, templates.as_deref())?;
    let cfg = Config::load_with_templates(&config, templates.as_deref())?;
    ensure!(
        runner::is_state_locked(&cfg.state_dir),
        "当前没有运行中的 Bridge 2.0 服务（{report}）"
    );
    scheduler::enqueue_control(&cfg.state_dir, &ControlRequest::ReloadConfig)?;
    println!("已向运行中的 Bridge 2.0 发送配置热更新请求（{report}）");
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
            println!("已登记个人微信来源，启动 run 时使用 --wechat 启用只读监听。");
        }
        ["preflight"] => {
            let report = Runner::preflight(
                &config.context("请提供 --config FILE")?,
                templates.as_deref(),
            )?;
            println!("{report}");
        }
        ["run", options @ ..] => {
            run_command(config.context("请提供 --config FILE")?, templates, options)?
        }
        ["trigger", virtual_id, options @ ..] => trigger_command(
            config.context("请提供 --config FILE")?,
            templates,
            virtual_id,
            options,
        )?,
        ["reset", session_id] => reset_command(
            config.context("请提供 --config FILE")?,
            templates,
            session_id,
        )?,
        ["reload"] => reload_command(config.context("请提供 --config FILE")?, templates)?,
        ["probe", executable] => {
            let info = backend::probe("codex", Path::new(executable), Duration::from_secs(15))?;
            println!("{}", serde_json::to_string(&info)?);
        }
        ["probe", "--backend", kind, executable] => {
            let info = backend::probe(kind, Path::new(executable), Duration::from_secs(15))?;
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
