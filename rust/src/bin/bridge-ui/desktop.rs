//! Desktop OS helpers for `bridge-ui`: native image file picker, path opener,
//! local WeChat folder discovery, and read-only WeChat SDK self-nickname lookup.
use anyhow::{Result, bail};
use std::{
    env,
    ffi::OsString,
    os::windows::{
        ffi::{OsStrExt, OsStringExt},
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
        process::CommandExt,
    },
    path::{Path, PathBuf},
    process::Command,
};
use windows_sys::Win32::{
    Foundation::{HWND, INVALID_HANDLE_VALUE},
    System::{
        Diagnostics::ToolHelp::{
            CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW,
            TH32CS_SNAPPROCESS,
        },
        Threading::CREATE_NO_WINDOW,
    },
    UI::Input::KeyboardAndMouse::GetActiveWindow,
};

#[repr(C)]
struct OpenFileNameW {
    struct_size: u32,
    hwnd_owner: HWND,
    instance: *mut core::ffi::c_void,
    filter: *const u16,
    custom_filter: *mut u16,
    max_custom_filter: u32,
    filter_index: u32,
    file: *mut u16,
    max_file: u32,
    file_title: *mut u16,
    max_file_title: u32,
    initial_dir: *const u16,
    title: *const u16,
    flags: u32,
    file_offset: u16,
    file_extension: u16,
    def_ext: *const u16,
    cust_data: isize,
    hook: *mut core::ffi::c_void,
    template_name: *const u16,
    pv_reserved: *mut core::ffi::c_void,
    dw_reserved: u32,
    flags_ex: u32,
}

#[link(name = "comdlg32")]
unsafe extern "system" {
    fn GetOpenFileNameW(ofn: *mut OpenFileNameW) -> i32;
}

const OFN_FILEMUSTEXIST: u32 = 0x0000_1000;
const OFN_PATHMUSTEXIST: u32 = 0x0000_0800;
const OFN_NOCHANGEDIR: u32 = 0x0000_0008;

fn to_wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain([0]).collect()
}

/// Open a native Windows image picker dialog. Returns `None` if cancelled.
pub(super) fn pick_image_file(initial_dir: Option<&Path>) -> Option<PathBuf> {
    let filter: Vec<u16> = "图片文件 (*.png;*.jpg;*.jpeg;*.webp;*.bmp)\0*.png;*.jpg;*.jpeg;*.webp;*.bmp\0所有文件 (*.*)\0*.*\0\0"
        .encode_utf16()
        .collect();
    let title = to_wide("选择个人微信 Bot 二维码名片图片");
    let init = initial_dir
        .filter(|p| p.is_dir())
        .map(|p| p.as_os_str().encode_wide().chain([0]).collect::<Vec<_>>());
    let mut buffer = vec![0u16; 32768];
    let mut ofn = OpenFileNameW {
        struct_size: std::mem::size_of::<OpenFileNameW>() as u32,
        hwnd_owner: unsafe { GetActiveWindow() },
        instance: std::ptr::null_mut(),
        filter: filter.as_ptr(),
        custom_filter: std::ptr::null_mut(),
        max_custom_filter: 0,
        filter_index: 1,
        file: buffer.as_mut_ptr(),
        max_file: buffer.len() as u32,
        file_title: std::ptr::null_mut(),
        max_file_title: 0,
        initial_dir: init.as_ref().map_or(std::ptr::null(), Vec::as_ptr),
        title: title.as_ptr(),
        flags: OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR,
        file_offset: 0,
        file_extension: 0,
        def_ext: std::ptr::null(),
        cust_data: 0,
        hook: std::ptr::null_mut(),
        template_name: std::ptr::null(),
        pv_reserved: std::ptr::null_mut(),
        dw_reserved: 0,
        flags_ex: 0,
    };
    let ok = unsafe { GetOpenFileNameW(&mut ofn) };
    if ok == 0 {
        return None;
    }
    let len = buffer.iter().position(|&c| c == 0).unwrap_or(buffer.len());
    if len == 0 {
        return None;
    }
    Some(PathBuf::from(OsString::from_wide(&buffer[..len])))
}

/// Open a folder in Explorer, an image in the system default image viewer, or text in Notepad.
pub(super) fn open_path(path: &Path) -> Result<()> {
    if !path.exists() {
        bail!("路径不存在 · {}", path.display());
    }
    let is_image = path
        .extension()
        .and_then(|e| e.to_str())
        .is_some_and(|ext| {
            matches!(
                ext.to_ascii_lowercase().as_str(),
                "png" | "jpg" | "jpeg" | "webp" | "bmp" | "gif"
            )
        });
    let app = if path.is_dir() || is_image {
        "explorer.exe"
    } else {
        "notepad.exe"
    };
    Command::new(app).arg(path).spawn()?;
    Ok(())
}

/// Resolve the local WeChat account directory if present on this machine,
/// falling back to the WeChat data root or Bridge `state_dir`.
pub(super) fn wechat_account_dir(account: &str, state_dir: &Path) -> PathBuf {
    if let Some(home) = env::var_os("USERPROFILE").map(PathBuf::from) {
        let roots = [
            home.join("Documents").join("xwechat_files"),
            home.join("Documents").join("WeChat Files"),
        ];
        if !account.trim().is_empty() {
            for root in &roots {
                let candidate = root.join(account.trim());
                if candidate.is_dir() {
                    return candidate;
                }
            }
        }
        for root in roots {
            if root.is_dir() {
                return root;
            }
        }
    }
    state_dir.to_path_buf()
}

/// Format a chosen QR image path cleanly relative to `state_dir` when inside it.
pub(super) fn qr_config_value(chosen: &Path, state_dir: &Path) -> String {
    if let (Ok(file), Ok(root)) = (chosen.canonicalize(), state_dir.canonicalize())
        && let Ok(rel) = file.strip_prefix(&root)
    {
        return rel.to_string_lossy().replace('\\', "/");
    }
    chosen.to_string_lossy().into_owned()
}

/// Check whether the local desktop WeChat client (`Weixin.exe` or `WeChat.exe`) is running.
pub(super) fn wechat_client_online() -> bool {
    let handle = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) };
    if handle == INVALID_HANDLE_VALUE {
        return false;
    }
    let snapshot = unsafe { OwnedHandle::from_raw_handle(handle) };
    let mut entry = PROCESSENTRY32W {
        dwSize: std::mem::size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    let mut ok = unsafe { Process32FirstW(snapshot.as_raw_handle(), &mut entry) };
    while ok != 0 {
        let len = entry.szExeFile.iter().take_while(|&&c| c != 0).count();
        let name = String::from_utf16_lossy(&entry.szExeFile[..len]);
        if name.eq_ignore_ascii_case("Weixin.exe") || name.eq_ignore_ascii_case("WeChat.exe") {
            return true;
        }
        ok = unsafe { Process32NextW(snapshot.as_raw_handle(), &mut entry) };
    }
    false
}

/// Strip the 4-character directory suffix from a WeChat account directory name to get the owner wxid.
pub(super) fn wechat_owner_wxid(account: &str) -> String {
    let trimmed = account.trim();
    if let Some((prefix, suffix)) = trimmed.rsplit_once('_')
        && suffix.len() == 4
        && suffix.chars().all(|c| c.is_ascii_alphanumeric())
        && !prefix.is_empty()
    {
        return prefix.to_owned();
    }
    trimmed.to_owned()
}

/// Read the personal WeChat Bot's own nickname from the SDK's cached `contact__contact.db`.
pub(super) fn wechat_sdk_nickname(python: &Path, state_dir: &Path, account: &str) -> Option<String> {
    if account.trim().is_empty() {
        return None;
    }
    let script = r#"
import json, re, sqlite3, sys
from contextlib import closing
from pathlib import Path
root, account = Path(sys.argv[1]), sys.argv[2]
cache = root / "database-cache" / "contact__contact.db"
if not cache.is_file():
    raise SystemExit(0)
owner = re.sub(r"_\w{4}$", "", account)
uri = cache.absolute().as_uri() + "?mode=ro&immutable=1"
with closing(sqlite3.connect(uri, uri=True)) as db:
    row = db.execute("SELECT NULLIF(trim(nick_name), '') FROM contact WHERE username = ?", (owner,)).fetchone()
    if row and row[0]:
        print(row[0])
"#;
    let out = Command::new(python)
        .creation_flags(CREATE_NO_WINDOW)
        .args(["-I", "-B", "-S", "-X", "utf8", "-c", script])
        .arg(state_dir)
        .arg(account)
        .output()
        .ok()?;
    let name = String::from_utf8(out.stdout).ok()?.trim().to_owned();
    (!name.is_empty()).then_some(name)
}
