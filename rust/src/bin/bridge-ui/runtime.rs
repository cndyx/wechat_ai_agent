//! Controls the Bridge 2.0 `bridge.exe` service in the explicitly selected runtime folder.
use anyhow::{Context, Result, ensure};
use bridge::{
    backend,
    scheduler::{self, ControlRequest, VirtualStateFile},
};
use serde::Deserialize;
use std::{
    collections::BTreeSet,
    ffi::OsString,
    fs::{self, File},
    io::{Read, Seek, SeekFrom, Write},
    os::windows::{ffi::OsStringExt, process::CommandExt},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, SystemTime},
};
use windows_sys::Win32::{
    Foundation::{CloseHandle, STILL_ACTIVE},
    System::Threading::{
        CREATE_NO_WINDOW, GetExitCodeProcess, OpenProcess, PROCESS_NAME_WIN32,
        PROCESS_QUERY_LIMITED_INFORMATION, QueryFullProcessImageNameW,
    },
};

#[derive(Clone, Deserialize)]
pub struct Runtime {
    #[serde(skip)]
    dir: PathBuf,
    cli: PathBuf,
    #[serde(default)]
    opencode_cli: Option<PathBuf>,
    pub(super) python: PathBuf,
    listener: PathBuf,
}

#[derive(Clone, Default)]
pub struct Snapshot {
    pub pid: Option<u32>,
    pub update_pending: bool,
    pub log: String,
    pub log_path: Option<PathBuf>,
    pub ready: usize,
    pub wechat: bool,
    pub virtual_state: VirtualStateFile,
}

fn running(pid: u32, exe: &Path) -> bool {
    let mut name = vec![0u16; 32768];
    let mut len = name.len() as u32;
    let mut code = 0;
    // This query-only handle is closed before any fallible path operations.
    let active = unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return false;
        }
        let ok =
            QueryFullProcessImageNameW(handle, PROCESS_NAME_WIN32, name.as_mut_ptr(), &mut len)
                != 0
                && GetExitCodeProcess(handle, &mut code) != 0
                && code == STILL_ACTIVE as u32;
        CloseHandle(handle);
        ok
    };
    if !active {
        return false;
    }
    let actual = PathBuf::from(OsString::from_wide(&name[..len as usize]));
    matches!((actual.canonicalize(), exe.canonicalize()), (Ok(a), Ok(b)) if a == b)
}

impl Snapshot {
    fn read_log(&mut self, path: &Path) -> Result<()> {
        // Startup messages are emitted once. Keep them available even after
        // they have scrolled out of the bounded display tail.
        const TAIL: u64 = 32 * 1024;
        let mut file = File::open(path)?;
        let len = file.metadata()?.len();
        let offset = len.saturating_sub(TAIL);
        let mut head = vec![];
        (&mut file)
            .take(offset.min(64 * 1024))
            .read_to_end(&mut head)?;
        file.seek(SeekFrom::Start(offset))?;
        let mut tail = vec![];
        file.take(TAIL).read_to_end(&mut tail)?;
        self.log = String::from_utf8_lossy(&tail).into_owned();
        if self.pid.is_some() {
            if offset > head.len() as u64 {
                head.push(b'\n');
            }
            head.extend(tail);
            let text = String::from_utf8_lossy(&head);
            let mut ready = BTreeSet::new();
            for line in text.lines() {
                if let Some((_, id)) = line.split_once("iLink 已就绪 · ") {
                    ready.insert(id.trim());
                } else if line.contains("个人微信只读监听已就绪") {
                    self.wechat = true;
                } else if line.contains("个人微信接入停止") {
                    self.wechat = false;
                }
            }
            self.ready = ready.len();
        }
        Ok(())
    }
}

fn is_service_log(name: &str) -> bool {
    (name.starts_with("bridge-") || name.starts_with("takeover-")) && name.ends_with(".log")
}

impl Runtime {
    pub fn load(dir: &Path) -> Result<Self> {
        let text = fs::read_to_string(dir.join("runtime.json")).context("无法读取 runtime.json")?;
        let mut runtime: Self = serde_json::from_str(text.trim_start_matches('\u{feff}'))?;
        for path in [&runtime.cli, &runtime.python, &runtime.listener] {
            ensure!(
                path.is_absolute(),
                "运行参数需要绝对路径 · {}",
                path.display()
            );
        }
        if let Some(oc) = &runtime.opencode_cli {
            ensure!(oc.is_absolute(), "OpenCode 运行参数需要绝对路径 · {}", oc.display());
        }
        runtime.dir = std::path::absolute(dir)?;
        Ok(runtime)
    }

    fn backend_exe(&self, backend_kind: &str) -> &Path {
        if backend_kind == "opencode" {
            self.opencode_cli.as_deref().unwrap_or(&self.cli)
        } else {
            &self.cli
        }
    }

    fn verified_pid(&self, text: &str) -> Option<u32> {
        text.trim_start_matches('\u{feff}')
            .trim()
            .parse()
            .ok()
            .filter(|&pid| running(pid, &self.dir.join("bridge.exe")))
    }

    fn pid(&self) -> Option<u32> {
        self.verified_pid(&fs::read_to_string(self.dir.join("bridge.pid")).ok()?)
    }

    pub fn snapshot(&self, state_dir: Option<&Path>) -> Snapshot {
        let virtual_state = state_dir
            .and_then(|dir| VirtualStateFile::load(dir).ok())
            .unwrap_or_default();
        let mut state = Snapshot {
            pid: self.pid(),
            update_pending: self.dir.join("bridge.next.exe").is_file(),
            virtual_state,
            ..Default::default()
        };
        let Ok(entries) = fs::read_dir(&self.dir) else {
            return state;
        };
        let latest = entries
            .flatten()
            .filter_map(|entry| {
                let name = entry.file_name();
                let name = name.to_str()?;
                if !is_service_log(name) {
                    return None;
                }
                Some((entry.metadata().ok()?.modified().ok()?, entry.path()))
            })
            .max();
        if let Some((_, path)) = latest {
            if let Err(e) = state.read_log(&path) {
                state.log = format!("读取运行日志失败 · {e}");
            }
            state.log_path = Some(path);
        }
        state
    }

    fn command(&self, action: &str) -> Command {
        let next = self.dir.join("bridge.next.exe");
        let mut cmd = Command::new(if action == "preflight" && next.is_file() {
            next
        } else {
            self.dir.join("bridge.exe")
        });
        cmd.current_dir(&self.dir)
            .creation_flags(CREATE_NO_WINDOW)
            .stdin(Stdio::null())
            .arg("--config")
            .arg(self.dir.join("bridge.yaml"))
            .arg("--templates")
            .arg(self.dir.join("templates.yaml"))
            .arg(action);
        cmd
    }

    // Windows locks the running executable. Install only once it has exited.
    fn install_pending(&self) -> Result<()> {
        let next = self.dir.join("bridge.next.exe");
        if next.is_file() {
            fs::rename(next, self.dir.join("bridge.exe")).context("无法更新 Bridge 服务程序")?;
        }
        Ok(())
    }

    pub fn start(&self, backend_kind: &str) -> Result<()> {
        let mut record = File::options()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(self.dir.join("bridge.pid"))?;
        record.try_lock().context("正在启动服务")?;
        let mut previous = String::new();
        record.read_to_string(&mut previous)?;
        ensure!(self.verified_pid(&previous).is_none(), "Bridge 2.0 服务已在运行");
        self.install_pending()?;
        let stop = self.dir.join("stop.request");
        if stop.exists() {
            fs::remove_file(stop)?;
        }
        let now: chrono::DateTime<chrono::Utc> = SystemTime::now().into();
        let log = File::create_new(
            self.dir
                .join(format!("bridge-{}.log", now.format("%Y%m%d-%H%M%S-%3f"))),
        )?;
        let pid = self
            .command("run")
            .arg("--backend-bin")
            .arg(self.backend_exe(backend_kind))
            .arg("--wechat")
            .arg(&self.python)
            .arg(&self.listener)
            .stdout(log.try_clone()?)
            .stderr(log)
            .spawn()
            .context("启动 Bridge 2.0 失败")?
            .id();
        record.rewind()?;
        record.set_len(0)?;
        writeln!(record, "{pid}")?;
        Ok(())
    }

    pub fn stop(&self) -> Result<()> {
        ensure!(self.pid().is_some(), "当前目录没有运行中的 Bridge 2.0 服务");
        fs::write(self.dir.join("stop.request"), b"")?;
        Ok(())
    }

    pub fn check(&self) -> Result<String> {
        let output = self.command("preflight").output().context("启动预检失败")?;
        let report = String::from_utf8_lossy(&[output.stdout, output.stderr].concat())
            .trim()
            .to_owned();
        ensure!(output.status.success(), "预检失败 · {report}");
        Ok(report)
    }

    pub fn trigger_virtual(&self, state_dir: &Path, virtual_id: &str) -> Result<()> {
        ensure!(
            self.pid().is_some(),
            "请先在运行概览页启动 Bridge 2.0 服务，再手动触发虚拟会话"
        );
        scheduler::enqueue_control(
            state_dir,
            &ControlRequest::TriggerVirtual {
                id: virtual_id.into(),
                reason: "管理面板手动触发".into(),
            },
        )?;
        Ok(())
    }

    pub fn reset_session(&self, state_dir: &Path, session_id: &str) -> Result<()> {
        ensure!(
            self.pid().is_some(),
            "请先启动 Bridge 2.0 服务，再重置会话"
        );
        scheduler::enqueue_control(
            state_dir,
            &ControlRequest::ResetSession {
                id: session_id.into(),
            },
        )?;
        Ok(())
    }

    pub fn reload_config(&self, state_dir: &Path) -> Result<()> {
        if self.pid().is_some() {
            scheduler::enqueue_control(state_dir, &ControlRequest::ReloadConfig)?;
        }
        Ok(())
    }

    pub fn probe(&self, backend_kind: &str) -> Result<bridge::codex_client::ProbeInfo> {
        backend::probe(
            backend_kind,
            self.backend_exe(backend_kind),
            Duration::from_secs(15),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn readiness_is_deduplicated_and_survives_a_long_log() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("bridge-test.log");
        let mut log = File::create(&path)?;
        writeln!(
            log,
            "个人微信只读监听已就绪\niLink 已就绪 · a\niLink 已就绪 · a\niLink 已就绪 · b"
        )?;
        log.write_all(&vec![b'x'; 128 * 1024])?;
        writeln!(log, "\n个人微信接入停止 · 测试")?;
        let mut state = Snapshot {
            pid: Some(1),
            ..Default::default()
        };
        state.read_log(&path)?;
        assert_eq!(state.ready, 2);
        assert!(!state.wechat);
        assert!(state.log.len() < 64 * 1024 && state.log.contains("接入停止"));
        Ok(())
    }

    #[test]
    fn preflight_uses_staged_build_without_overwriting_the_running_version() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let runtime = Runtime {
            dir: dir.path().to_owned(),
            cli: PathBuf::new(),
            opencode_cli: None,
            python: PathBuf::new(),
            listener: PathBuf::new(),
        };
        let installed = dir.path().join("bridge.exe");
        let staged = dir.path().join("bridge.next.exe");
        fs::write(&installed, "old")?;
        fs::write(&staged, "new")?;
        assert!(runtime.snapshot(None).update_pending);
        assert_eq!(runtime.command("preflight").get_program(), staged);
        assert_eq!(fs::read_to_string(&installed)?, "old");
        runtime.install_pending()?;
        assert_eq!(fs::read_to_string(&installed)?, "new");
        assert!(!runtime.snapshot(None).update_pending);
        assert_eq!(runtime.command("preflight").get_program(), installed);
        assert_eq!(runtime.command("run").get_program(), installed);
        Ok(())
    }

    #[test]
    fn stale_pid_cannot_stop_another_process() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let exe = std::env::current_exe()?;
        assert!(running(std::process::id(), &exe));
        fs::write(dir.path().join("bridge.exe"), b"mock")?;
        fs::write(
            dir.path().join("bridge.pid"),
            std::process::id().to_string(),
        )?;
        fs::write(
            dir.path().join("runtime.json"),
            serde_json::to_vec(&serde_json::json!({"cli":exe, "python":exe, "listener":exe}))?,
        )?;
        let runtime = Runtime::load(dir.path())?;
        assert!(runtime.snapshot(None).pid.is_none());
        assert!(runtime.stop().is_err());
        assert!(!dir.path().join("stop.request").exists());
        Ok(())
    }
}
