//! Read-only check of the window discovery rules in relay/wechat_windows.py.
use std::collections::HashSet;
use std::io::{self, Read};
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use windows_sys::Win32::Foundation::{ERROR_NO_MORE_FILES, HWND, INVALID_HANDLE_VALUE, LPARAM};
use windows_sys::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW, TH32CS_SNAPPROCESS,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetClassNameW, GetWindowTextLengthW, GetWindowTextW, GetWindowThreadProcessId,
    IsWindowVisible,
};

fn wechat_pids() -> io::Result<HashSet<u32>> {
    let handle = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) };
    if handle == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // The snapshot is owned by this call and closed on return.
    let snapshot = unsafe { OwnedHandle::from_raw_handle(handle) };
    let mut entry = PROCESSENTRY32W {
        dwSize: size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    let mut pids = HashSet::new();
    let mut ok = unsafe { Process32FirstW(snapshot.as_raw_handle(), &mut entry) };
    while ok != 0 {
        let len = entry.szExeFile.iter().take_while(|&&c| c != 0).count();
        let name = String::from_utf16_lossy(&entry.szExeFile[..len]);
        if name.eq_ignore_ascii_case("Weixin.exe") || name.eq_ignore_ascii_case("WeChat.exe") {
            pids.insert(entry.th32ProcessID);
        }
        ok = unsafe { Process32NextW(snapshot.as_raw_handle(), &mut entry) };
    }
    let error = io::Error::last_os_error();
    if error.raw_os_error() != Some(ERROR_NO_MORE_FILES as i32) {
        return Err(error);
    }
    Ok(pids)
}

#[derive(Default)]
struct Windows {
    pids: HashSet<u32>,
    main: bool,
    chats: HashSet<String>,
}

impl Windows {
    fn record(&mut self, class: &str, title: String, visible: bool) {
        if !class.ends_with("QWindowIcon") || title.is_empty() {
            return;
        }
        if matches!(title.as_str(), "微信" | "Weixin" | "WeChat") {
            self.main = true;
        } else if visible {
            // Minimized and virtual-desktop-cloaked windows still count.
            self.chats.insert(title);
        }
    }

    fn scan() -> io::Result<Self> {
        let mut result = Self {
            pids: wechat_pids()?,
            ..Self::default()
        };
        // EnumWindows visits synchronously on this thread. The pointer stays valid until return.
        if unsafe { EnumWindows(Some(visit), (&mut result as *mut Self) as LPARAM) } == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(result)
    }
}

unsafe extern "system" fn visit(hwnd: HWND, data: LPARAM) -> i32 {
    // Only called by scan; all buffers live for the duration of each Win32 call.
    unsafe {
        let found = &mut *(data as *mut Windows);
        let mut pid = 0;
        GetWindowThreadProcessId(hwnd, &mut pid);
        if !found.pids.contains(&pid) {
            return 1;
        }
        let mut class = [0; 256];
        let n = GetClassNameW(hwnd, class.as_mut_ptr(), class.len() as i32);
        let class = String::from_utf16_lossy(&class[..n as usize]);
        let mut title = vec![0; GetWindowTextLengthW(hwnd) as usize + 1];
        let n = GetWindowTextW(hwnd, title.as_mut_ptr(), title.len() as i32);
        found.record(
            &class,
            String::from_utf16_lossy(&title[..n as usize]),
            IsWindowVisible(hwnd) != 0,
        );
    }
    1
}

fn main() -> io::Result<()> {
    let result = Windows::scan()?;
    println!(
        "main={} unique_chat_titles={}",
        result.main,
        result.chats.len()
    );
    // Compare UTF-8 titles in memory only. No contact names in logs or command arguments.
    if std::env::args().nth(1).as_deref() == Some("--compare") {
        let mut input = String::new();
        io::stdin().read_to_string(&mut input)?;
        let expected: HashSet<_> = input.split_terminator('\0').map(String::from).collect();
        if expected != result.chats {
            return Err(io::Error::other("chat titles differ"));
        }
        println!("titles_match=true");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hidden_main_is_present_but_hidden_chats_and_popups_are_ignored() {
        let mut set = Windows::default();
        set.record("QtQWindowIcon", "微信".into(), false);
        set.record("QtQWindowIcon", "甲".into(), false);
        set.record("Popup", "乙".into(), true);
        set.record("QtQWindowIcon", String::new(), true);
        assert!(set.main);
        assert!(set.chats.is_empty());
    }

    #[test]
    fn preserves_complete_distinct_titles() {
        let mut set = Windows::default();
        for name in ["甲", "甲", "甲（公司）", "📎 群"] {
            set.record("Qt51514QWindowIcon", name.into(), true);
        }
        assert_eq!(set.chats.len(), 3);
        assert!(set.chats.contains("甲（公司）"));
    }
}
