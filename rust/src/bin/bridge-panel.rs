#![cfg_attr(windows, windows_subsystem = "windows")]

#[path = "../panel.rs"]
mod panel;

use anyhow::{Result, bail};
use std::{env, path::PathBuf, process::ExitCode};

const USAGE: &str = "bridge-panel.exe --config <配置文件> [--templates <模板文件>] [--check]";

fn run() -> Result<()> {
    let mut args = env::args_os().skip(1);
    let mut path = None;
    let mut templates = None;
    let mut check = false;
    while let Some(arg) = args.next() {
        if arg == "--config" || arg == "--templates" {
            let Some(value) = args
                .next()
                .filter(|v| !v.to_string_lossy().starts_with("--"))
            else {
                bail!("{USAGE}")
            };
            if arg == "--config" {
                path = Some(PathBuf::from(value))
            } else {
                templates = Some(PathBuf::from(value))
            }
        } else if arg == "--check" {
            check = true;
        } else if arg == "--help" || arg == "-h" {
            println!("{USAGE}");
            return Ok(());
        } else {
            bail!("{USAGE}");
        }
    }
    let Some(path) = path else { bail!("{USAGE}") };
    if check {
        let view = panel::View::load(&path, templates.as_deref())?;
        println!("{}", view.summary);
        return Ok(());
    }
    #[cfg(windows)]
    return panel::windows::show(&path, templates.as_deref());
    #[cfg(not(windows))]
    bail!("此面板需在 Windows 运行，可以使用 --check 校验配置");
}

fn main() -> ExitCode {
    // The GUI subsystem keeps normal startup free of a console window.
    #[cfg(windows)]
    if env::args_os().any(|arg| arg == "--check" || arg == "--help" || arg == "-h") {
        use windows_sys::Win32::System::Console::{ATTACH_PARENT_PROCESS, AttachConsole};
        unsafe {
            AttachConsole(ATTACH_PARENT_PROCESS);
        }
    }
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("无法打开管理面板 · {e}");
            ExitCode::FAILURE
        }
    }
}
