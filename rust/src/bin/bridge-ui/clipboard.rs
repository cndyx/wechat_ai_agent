use anyhow::{Result, bail, ensure};
use windows_sys::Win32::{
    Foundation::GlobalFree,
    System::{
        DataExchange::{CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData},
        Memory::{GMEM_MOVEABLE, GlobalAlloc, GlobalLock, GlobalUnlock},
        Ole::CF_UNICODETEXT,
    },
    UI::Input::KeyboardAndMouse::GetActiveWindow,
};

/// Called on the panel's UI thread so the clipboard has a window owner.
pub(super) fn copy(text: &str) -> Result<()> {
    let wide: Vec<_> = text.encode_utf16().chain([0]).collect();
    unsafe {
        let owner = GetActiveWindow();
        ensure!(!owner.is_null(), "请在管理面板中复制 ID");
        let block = GlobalAlloc(GMEM_MOVEABLE, std::mem::size_of_val(wide.as_slice()));
        ensure!(!block.is_null(), "无法分配剪贴板内存");
        let buffer = GlobalLock(block).cast::<u16>();
        if buffer.is_null() {
            GlobalFree(block);
            bail!("无法写入剪贴板内存");
        }
        buffer.copy_from_nonoverlapping(wide.as_ptr(), wide.len());
        GlobalUnlock(block);

        if OpenClipboard(owner) == 0 {
            GlobalFree(block);
            bail!("暂时无法打开剪贴板");
        }
        // A successful SetClipboardData transfers ownership of the allocation to Windows.
        let copied =
            EmptyClipboard() != 0 && !SetClipboardData(u32::from(CF_UNICODETEXT), block).is_null();
        CloseClipboard();
        if !copied {
            GlobalFree(block);
            bail!("写入剪贴板失败");
        }
    }
    Ok(())
}
