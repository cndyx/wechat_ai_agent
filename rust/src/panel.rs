pub use bridge::panel_data::{GROUPS, View};

#[cfg(windows)]
pub mod windows {
    use super::{GROUPS, View};
    use anyhow::{Result, ensure};
    use std::{
        mem::size_of,
        path::Path,
        ptr::{null, null_mut},
    };
    use windows_sys::{
        Win32::{
            Foundation::*,
            Graphics::Gdi::*,
            System::LibraryLoader::GetModuleHandleW,
            UI::{Controls::*, HiDpi::*, Input::KeyboardAndMouse::*, WindowsAndMessaging::*},
        },
        core::{PCWSTR, w},
    };

    const TITLE: i32 = 101;
    const REFRESH: i32 = 102;
    const MIN: i32 = 103;
    const MAX: i32 = 104;
    const CLOSE: i32 = 105;
    const SUMMARY: i32 = 106;
    const LIST: i32 = 107;
    const PREVIEW: i32 = 108;
    const DETAIL: i32 = 109;
    const SOURCES: i32 = 110;
    const TEMPLATES: i32 = 111;
    const DIALOG: i32 = 112;
    const PROMPTS: i32 = 113;
    const MENU: i32 = 114;
    const RELOAD: u32 = WM_APP + 1;
    const SELECT: u32 = WM_APP + 2;
    const DPI: u32 = WM_APP + 3;
    const SOURCE_HEADERS: [&str; 5] = [
        "显示名称",
        "消息入口 ID",
        "资料转入 / 回复到",
        "角色",
        "模型会话 ID",
    ];
    const TEMPLATE_HEADERS: [&str; 3] = ["名称", "模板 ID", "正文变量"];

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain([0]).collect()
    }

    fn scale(n: i32, dpi: u32) -> i32 {
        (n * dpi as i32 + 48) / 96
    }

    fn columns(width: i32, dpi: u32, templates: bool) -> Vec<i32> {
        if templates {
            let key = scale(224, dpi);
            return vec![key, key, width - 2 * key];
        }
        let (name, role) = (scale(158, dpi), scale(124, dpi));
        let flex = (width - name - role) / 3;
        vec![name, flex, flex, role, width - name - role - 2 * flex]
    }

    fn layout(hwnd: HWND) {
        unsafe {
            let list = GetDlgItem(hwnd, LIST);
            if list.is_null() || IsIconic(hwnd) != 0 {
                return;
            }
            let dpi = GetDpiForWindow(hwnd);
            let px = |n| scale(n, dpi);
            let mut rect = RECT::default();
            GetClientRect(hwnd, &mut rect);
            let margin = px(18);
            let width = rect.right - 2 * margin;
            let templates = SendMessageW(GetDlgItem(hwnd, TEMPLATES), BM_GETCHECK, 0, 0) != 0;
            let top = px(91);
            let height = (rect.bottom - top - px(56)) / 2;
            let mov = |id, x, y, w, h| MoveWindow(GetDlgItem(hwnd, id), x, y, w, h, 1);
            mov(TITLE, margin, px(15), px(93), px(30));
            mov(SOURCES, margin + px(96), px(10), px(113), px(32));
            mov(TEMPLATES, margin + px(211), px(10), px(130), px(32));
            mov(
                REFRESH,
                rect.right - margin - px(212),
                px(10),
                px(80),
                px(32),
            );
            for (id, offset) in [(MIN, 120), (MAX, 80), (CLOSE, 40)] {
                mov(id, rect.right - margin - px(offset), px(10), px(38), px(32));
            }
            for id in [DIALOG, PROMPTS, MENU] {
                mov(id, margin + px((id - DIALOG) * 77), px(50), px(75), px(30));
            }
            let offset = if templates { px(245) } else { 0 };
            mov(SUMMARY, margin + offset, px(55), width - offset, px(28));
            mov(LIST, margin, top, width, height);
            mov(PREVIEW, margin, top + height + px(10), width, px(25));
            mov(
                DETAIL,
                margin,
                top + height + px(37),
                width,
                rect.bottom - top - height - px(37) - margin,
            );
            let table_width = width - GetSystemMetricsForDpi(SM_CXVSCROLL, dpi) - px(4);
            for (column, size) in columns(table_width, dpi, templates).into_iter().enumerate() {
                SendMessageW(list, LVM_SETCOLUMNWIDTH, column, size as isize);
            }
            let label = if IsZoomed(hwnd) != 0 {
                w!("❐")
            } else {
                w!("□")
            };
            SetWindowTextW(GetDlgItem(hwnd, MAX), label);
        }
    }

    fn font(hwnd: HWND, old: HFONT) -> HFONT {
        unsafe {
            let dpi = GetDpiForWindow(hwnd);
            let new = CreateFontW(
                -scale(15, dpi),
                0,
                0,
                0,
                FW_NORMAL as i32,
                0,
                0,
                0,
                DEFAULT_CHARSET as u32,
                0,
                0,
                CLEARTYPE_QUALITY as u32,
                0,
                w!("Microsoft YaHei UI"),
            );
            if new.is_null() {
                return old;
            }
            for id in TITLE..=MENU {
                SendMessageW(GetDlgItem(hwnd, id), WM_SETFONT, new as usize, 1);
            }
            if !old.is_null() {
                DeleteObject(old);
            }
            new
        }
    }

    // All application data stays in show()'s event loop. Win32 notices are
    // synchronous, so post selection/refresh requests instead of borrowing the
    // view inside a reentrant notification.
    unsafe extern "system" fn proc(hwnd: HWND, msg: u32, w: WPARAM, l: LPARAM) -> LRESULT {
        unsafe {
            match msg {
                WM_GETMINMAXINFO => {
                    let info = &mut *(l as *mut MINMAXINFO);
                    let dpi = GetDpiForWindow(hwnd).max(96);
                    let mut screen = MONITORINFO {
                        cbSize: size_of::<MONITORINFO>() as u32,
                        ..Default::default()
                    };
                    if GetMonitorInfoW(
                        MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST),
                        &mut screen,
                    ) != 0
                    {
                        let area = screen.rcWork;
                        info.ptMaxPosition = POINT {
                            x: area.left - screen.rcMonitor.left,
                            y: area.top - screen.rcMonitor.top,
                        };
                        info.ptMaxSize = POINT {
                            x: area.right - area.left,
                            y: area.bottom - area.top,
                        };
                    }
                    info.ptMinTrackSize = POINT {
                        x: scale(760, dpi).min(info.ptMaxSize.x),
                        y: scale(465, dpi).min(info.ptMaxSize.y),
                    };
                }
                WM_NCHITTEST => {
                    let hit = DefWindowProcW(hwnd, msg, w, l);
                    let mut pt = POINT {
                        x: l as i16 as i32,
                        y: (l >> 16) as i16 as i32,
                    };
                    ScreenToClient(hwnd, &mut pt);
                    let mut rect = RECT::default();
                    GetClientRect(hwnd, &mut rect);
                    let dpi = GetDpiForWindow(hwnd);
                    return if hit == HTCLIENT as isize
                        && pt.y < scale(46, dpi)
                        && (pt.x < scale(112, dpi)
                            || pt.x > scale(360, dpi) && pt.x < rect.right - scale(235, dpi))
                    {
                        HTCAPTION as isize
                    } else {
                        hit
                    };
                }
                WM_COMMAND => match (w & 0xffff) as i32 {
                    REFRESH | SOURCES..=MENU => {
                        PostMessageW(hwnd, RELOAD, w & 0xffff, 0);
                    }
                    MIN => {
                        ShowWindow(hwnd, SW_MINIMIZE);
                    }
                    MAX => {
                        ShowWindow(
                            hwnd,
                            if IsZoomed(hwnd) != 0 {
                                SW_RESTORE
                            } else {
                                SW_MAXIMIZE
                            },
                        );
                    }
                    CLOSE => {
                        DestroyWindow(hwnd);
                    }
                    _ => {}
                },
                WM_SIZE => layout(hwnd),
                WM_DPICHANGED => {
                    let rect = &*(l as *const RECT);
                    SetWindowPos(
                        hwnd,
                        null_mut(),
                        rect.left,
                        rect.top,
                        rect.right - rect.left,
                        rect.bottom - rect.top,
                        SWP_NOACTIVATE | SWP_NOZORDER,
                    );
                    PostMessageW(hwnd, DPI, 0, 0);
                }
                WM_NOTIFY => {
                    let hdr = &*(l as *const NMHDR);
                    if hdr.idFrom == LIST as usize && hdr.code == LVN_ITEMCHANGED {
                        let change = &*(l as *const NMLISTVIEW);
                        if (change.uOldState ^ change.uNewState) & LVIS_SELECTED != 0 {
                            PostMessageW(hwnd, SELECT, 0, 0);
                        }
                    }
                }
                WM_DESTROY => {
                    PostQuitMessage(0);
                }
                _ => return DefWindowProcW(hwnd, msg, w, l),
            }
            0
        }
    }

    fn create() -> Result<HWND> {
        unsafe {
            SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
            let module = GetModuleHandleW(null());
            let common = INITCOMMONCONTROLSEX {
                dwSize: size_of::<INITCOMMONCONTROLSEX>() as u32,
                dwICC: ICC_LISTVIEW_CLASSES,
            };
            ensure!(InitCommonControlsEx(&common) != 0, "无法初始化系统列表控件");
            let class = WNDCLASSW {
                lpfnWndProc: Some(proc),
                hInstance: module,
                hCursor: LoadCursorW(null_mut(), IDC_ARROW),
                hbrBackground: GetSysColorBrush(COLOR_BTNFACE),
                lpszClassName: w!("BridgeSourcePanel"),
                ..Default::default()
            };
            ensure!(RegisterClassW(&class) != 0, "无法注册面板窗口");
            let dpi = GetDpiForSystem();
            let mut area = RECT::default();
            ensure!(
                SystemParametersInfoW(SPI_GETWORKAREA, 0, (&raw mut area).cast(), 0) != 0,
                "无法读取桌面工作区域"
            );
            let width = scale(1140, dpi).min(area.right - area.left);
            let height = scale(710, dpi).min(area.bottom - area.top);
            let hwnd = CreateWindowExW(
                0,
                class.lpszClassName,
                w!("Bridge 2.0 · 来源与会话"),
                WS_POPUP
                    | WS_THICKFRAME
                    | WS_SYSMENU
                    | WS_MINIMIZEBOX
                    | WS_MAXIMIZEBOX
                    | WS_CLIPCHILDREN,
                area.left + (area.right - area.left - width) / 2,
                area.top + (area.bottom - area.top - height) / 2,
                width,
                height,
                null_mut(),
                null_mut(),
                module,
                null(),
            );
            ensure!(!hwnd.is_null(), "无法创建管理面板");
            let child = |id: i32, kind: PCWSTR, text: PCWSTR, style: u32| {
                let handle = CreateWindowExW(
                    0,
                    kind,
                    text,
                    WS_CHILD | WS_VISIBLE | style,
                    0,
                    0,
                    0,
                    0,
                    hwnd,
                    id as usize as HMENU,
                    module,
                    null(),
                );
                ensure!(!handle.is_null(), "无法创建控件 {id}");
                Ok::<_, anyhow::Error>(handle)
            };
            child(TITLE, WC_STATICW, w!("Bridge 2.0"), 0)?;
            let tab = WS_TABSTOP | (BS_CHECKBOX | BS_PUSHLIKE) as u32;
            child(SOURCES, WC_BUTTONW, w!("来源与会话"), tab)?;
            child(TEMPLATES, WC_BUTTONW, w!("提示词与消息"), tab)?;
            for (idx, group) in GROUPS.iter().enumerate() {
                child(DIALOG + idx as i32, WC_BUTTONW, wide(group).as_ptr(), tab)?;
            }
            child(REFRESH, WC_BUTTONW, w!("刷新  F5"), WS_TABSTOP)?;
            child(MIN, WC_BUTTONW, w!("—"), 0)?;
            child(MAX, WC_BUTTONW, w!("□"), 0)?;
            child(CLOSE, WC_BUTTONW, w!("×"), 0)?;
            child(SUMMARY, WC_STATICW, w!(""), 0)?;
            let list = child(
                LIST,
                WC_LISTVIEWW,
                w!(""),
                WS_TABSTOP | WS_BORDER | LVS_REPORT | LVS_SINGLESEL | LVS_SHOWSELALWAYS,
            )?;
            SendMessageW(
                list,
                LVM_SETEXTENDEDLISTVIEWSTYLE,
                0,
                (LVS_EX_FULLROWSELECT | LVS_EX_LABELTIP | LVS_EX_DOUBLEBUFFER) as isize,
            );
            child(PREVIEW, WC_STATICW, w!("会话基础指令预览"), 0)?;
            let detail = child(
                DETAIL,
                WC_EDITW,
                w!(""),
                WS_TABSTOP
                    | WS_BORDER
                    | WS_VSCROLL
                    | (ES_READONLY | ES_MULTILINE | ES_AUTOVSCROLL) as u32,
            )?;
            SendMessageW(detail, EM_SETLIMITTEXT, 0, 0);
            Ok(hwnd)
        }
    }

    fn selected(list: HWND) -> usize {
        unsafe { SendMessageW(list, LVM_GETNEXTITEM, usize::MAX, LVNI_SELECTED as isize) as usize }
    }

    struct Panel<'a> {
        hwnd: HWND,
        path: &'a Path,
        templates: Option<&'a Path>,
        view: View,
        // Page zero lists sources. Pages 1..=3 contain the template groups.
        page: usize,
        group: usize,
        selected_ids: [String; 4],
    }

    impl<'a> Panel<'a> {
        fn new(hwnd: HWND, path: &'a Path, templates: Option<&'a Path>) -> Self {
            Self {
                hwnd,
                path,
                templates,
                view: View::default(),
                page: 0,
                group: 1,
                selected_ids: Default::default(),
            }
        }

        fn preview(&self) {
            unsafe {
                let current = selected(GetDlgItem(self.hwnd, LIST));
                let text = self
                    .view
                    .preview(self.page, current)
                    .replace("\r\n", "\n")
                    .replace('\n', "\r\n");
                SetWindowTextW(GetDlgItem(self.hwnd, DETAIL), wide(&text).as_ptr());
            }
        }

        fn update(&mut self, command: i32) {
            let list = unsafe { GetDlgItem(self.hwnd, LIST) };
            if let Some(row) = self.view.page(self.page).get(selected(list)) {
                self.selected_ids[self.page].clone_from(&row.cells[1]);
            }
            match command {
                SOURCES => self.page = 0,
                TEMPLATES => self.page = self.group,
                DIALOG..=MENU => {
                    self.group = (command - DIALOG + 1) as usize;
                    self.page = self.group;
                }
                _ => {
                    self.view = View::load(self.path, self.templates).unwrap_or_else(|err| View {
                        summary: "配置暂时无法读取，请检查文件后刷新。".into(),
                        hint: format!("{}\n\n{err}", self.path.display()),
                        ..View::default()
                    });
                }
            }
            self.populate(list);
        }

        fn populate(&self, list: HWND) {
            let hwnd = self.hwnd;
            let templates = self.page != 0;
            let rows = self.view.page(self.page);
            let headers: &[&str] = if templates {
                &TEMPLATE_HEADERS
            } else {
                &SOURCE_HEADERS
            };
            unsafe {
                for id in SOURCES..=MENU {
                    let button = GetDlgItem(hwnd, id);
                    let active = match id {
                        SOURCES => !templates,
                        TEMPLATES => templates,
                        _ => (id - DIALOG + 1) as usize == self.page,
                    };
                    SendMessageW(button, BM_SETCHECK, active as usize, 0);
                    if id >= DIALOG {
                        let visible = if templates {
                            SWP_SHOWWINDOW
                        } else {
                            SWP_HIDEWINDOW
                        };
                        SetWindowPos(
                            button,
                            null_mut(),
                            0,
                            0,
                            0,
                            0,
                            SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | visible,
                        );
                    }
                }
                let summary = if templates && !rows.is_empty() {
                    format!(
                        "只读预览　·　本组 {} 项　·　共 {} 个模板",
                        rows.len(),
                        self.view.groups.iter().map(Vec::len).sum::<usize>()
                    )
                } else {
                    self.view.summary.clone()
                };
                SetWindowTextW(GetDlgItem(hwnd, SUMMARY), wide(&summary).as_ptr());
                SetWindowTextW(
                    GetDlgItem(hwnd, PREVIEW),
                    if templates {
                        w!("正文")
                    } else {
                        w!("会话基础指令预览")
                    },
                );
                SendMessageW(list, WM_SETREDRAW, 0, 0);
                SendMessageW(list, LVM_DELETEALLITEMS, 0, 0);
                let head = SendMessageW(list, LVM_GETHEADER, 0, 0) as HWND;
                let count = SendMessageW(head, HDM_GETITEMCOUNT, 0, 0).max(0) as usize;
                for column in (headers.len()..count).rev() {
                    SendMessageW(list, LVM_DELETECOLUMN, column, 0);
                }
                for (i, title) in headers.iter().enumerate() {
                    let mut name = wide(title);
                    let header = LVCOLUMNW {
                        mask: LVCF_TEXT,
                        pszText: name.as_mut_ptr(),
                        ..Default::default()
                    };
                    let cmd = if i < count {
                        LVM_SETCOLUMNW
                    } else {
                        LVM_INSERTCOLUMNW
                    };
                    SendMessageW(list, cmd, i, &raw const header as isize);
                }
                layout(hwnd);
                for (row, source) in rows.iter().enumerate() {
                    for (column, value) in source.cells.iter().enumerate() {
                        let mut text = wide(value);
                        let item = LVITEMW {
                            mask: LVIF_TEXT,
                            iItem: row as i32,
                            iSubItem: column as i32,
                            pszText: text.as_mut_ptr(),
                            ..Default::default()
                        };
                        let cmd = if column == 0 {
                            LVM_INSERTITEMW
                        } else {
                            LVM_SETITEMTEXTW
                        };
                        SendMessageW(list, cmd, row, &raw const item as isize);
                    }
                }
                if let Some(index) = self
                    .view
                    .selection(self.page, &self.selected_ids[self.page])
                {
                    let flags = LVIS_FOCUSED | LVIS_SELECTED;
                    let item = LVITEMW {
                        stateMask: flags,
                        state: flags,
                        ..Default::default()
                    };
                    SendMessageW(list, LVM_SETITEMSTATE, index, &raw const item as isize);
                    SendMessageW(list, LVM_ENSUREVISIBLE, index, 0);
                }
                SendMessageW(list, WM_SETREDRAW, 1, 0);
                InvalidateRect(list, null(), 1);

                self.preview();
            }
        }
    }

    pub fn show(path: &Path, templates: Option<&Path>) -> Result<()> {
        let hwnd = create()?;
        unsafe {
            let mut current_font = font(hwnd, null_mut());
            let mut panel = Panel::new(hwnd, path, templates);
            panel.update(REFRESH);
            ShowWindow(hwnd, SW_SHOW);
            let list = GetDlgItem(hwnd, LIST);
            SetFocus(list);
            let mut msg = MSG::default();
            loop {
                match GetMessageW(&mut msg, null_mut(), 0, 0) {
                    0 => break,
                    -1 => return Err(std::io::Error::last_os_error().into()),
                    _ => {}
                }
                match msg.message {
                    RELOAD if msg.hwnd == hwnd => panel.update(msg.wParam as i32),
                    SELECT if msg.hwnd == hwnd => panel.preview(),
                    DPI if msg.hwnd == hwnd => {
                        current_font = font(hwnd, current_font);
                        layout(hwnd);
                    }
                    WM_KEYDOWN if msg.wParam == VK_F5 as usize => {
                        PostMessageW(hwnd, RELOAD, REFRESH as usize, 0);
                    }
                    WM_KEYDOWN
                        if msg.hwnd == GetDlgItem(hwnd, DETAIL)
                            && msg.wParam == VK_A as usize
                            && GetKeyState(VK_CONTROL.into()) < 0 =>
                    {
                        SendMessageW(msg.hwnd, EM_SETSEL, 0, -1);
                    }
                    _ if IsDialogMessageW(hwnd, &msg) == 0 => {
                        TranslateMessage(&msg);
                        DispatchMessageW(&msg);
                    }
                    _ => {}
                }
            }
            if !current_font.is_null() {
                DeleteObject(current_font);
            }
        }
        Ok(())
    }

    #[test]
    fn hidden_controls_show_the_selected_source_and_refresh() -> Result<()> {
        // Do not call show(), activate the window, or send input to the desktop.
        let hwnd = create()?;
        let cfg = Path::new("../tests/fixtures/v1.1/sample.yaml");
        unsafe {
            assert_eq!(IsWindowVisible(hwnd), 0);
            let face = font(hwnd, null_mut());
            layout(hwnd);
            let list = GetDlgItem(hwnd, LIST);
            let detail = GetDlgItem(hwnd, DETAIL);
            let read_detail = || {
                let mut text = vec![0; GetWindowTextLengthW(detail) as usize + 1];
                let len = GetWindowTextW(detail, text.as_mut_ptr(), text.len() as i32);
                String::from_utf16_lossy(&text[..len as usize])
            };
            let mut panel = Panel::new(hwnd, cfg, None);
            panel.selected_ids[0] = "10001@chatroom".into();
            panel.update(REFRESH);
            assert_eq!(SendMessageW(list, LVM_GETITEMCOUNT, 0, 0), 4);
            assert_eq!(selected(list), 3);
            assert!(read_detail().contains("wecom:fixture_ops"));
            assert_ne!(GetWindowLongW(detail, GWL_STYLE) & ES_READONLY, 0);
            for (i, row) in panel.view.rows.iter().enumerate() {
                for (column, value) in row.cells.iter().enumerate() {
                    let mut text = [0u16; 256];
                    let item = LVITEMW {
                        iSubItem: column as i32,
                        pszText: text.as_mut_ptr(),
                        cchTextMax: text.len() as i32,
                        ..Default::default()
                    };
                    let len = SendMessageW(list, LVM_GETITEMTEXTW, i, &raw const item as isize);
                    assert_eq!(String::from_utf16_lossy(&text[..len as usize]), *value);
                }
            }
            let columns = || {
                SendMessageW(
                    SendMessageW(list, LVM_GETHEADER, 0, 0) as HWND,
                    HDM_GETITEMCOUNT,
                    0,
                    0,
                )
            };
            assert_eq!(columns(), 5);
            panel.update(TEMPLATES);
            assert_eq!(columns(), 3);
            let mut total = 0;
            for tab in [DIALOG, PROMPTS, MENU] {
                panel.update(tab);
                let text = read_detail();
                let count = SendMessageW(list, LVM_GETITEMCOUNT, 0, 0);
                assert!(count > 0);
                total += count;
                assert_eq!(
                    text.replace("\r\n", "\n"),
                    panel.view.page(panel.page)[0].detail
                );
            }
            assert_eq!(
                total as usize,
                bridge::templates::Templates::new(&Default::default())?.len()
            );
            panel.update(PROMPTS);
            let idx = panel.view.selection(2, "private_request").unwrap();
            let flags = LVIS_FOCUSED | LVIS_SELECTED;
            let item = LVITEMW {
                stateMask: flags,
                state: flags,
                ..Default::default()
            };
            SendMessageW(list, LVM_SETITEMSTATE, idx, &raw const item as isize);
            panel.preview();
            assert!(read_detail().contains("<request.content>"));
            panel.update(REFRESH);
            assert_eq!(selected(list), idx);
            panel.update(SOURCES);
            assert_eq!(columns(), 5);
            assert_eq!(selected(list), 3);
            assert!(read_detail().contains("wecom:fixture_ops"));
            panel.update(TEMPLATES);
            assert_eq!(selected(list), idx);
            assert!(read_detail().contains("<request.content>"));
            panel.update(SOURCES);
            panel.templates = Some(Path::new("missing-templates.yaml"));
            panel.update(REFRESH);
            assert_eq!(SendMessageW(list, LVM_GETITEMCOUNT, 0, 0), 0);
            assert!(read_detail().contains("无法读取模板文件"));
            panel.selected_ids[0] = "wxid_fixture_peer".into();
            panel.templates = None;
            panel.update(REFRESH);
            assert!(read_detail().contains("资料转入 ilink:demo:peer"));
            assert!(read_detail().contains("thread-demo"));
            assert_eq!(IsWindowVisible(hwnd), 0);
            DestroyWindow(hwnd);
            DeleteObject(face);
        }
        Ok(())
    }

    #[test]
    fn columns_fit_different_dpi() {
        for dpi in [96, 144, 192] {
            for width in [735, 1000, 1500] {
                let scaled = scale(width, dpi);
                for templates in [false, true] {
                    let cols = columns(scaled, dpi, templates);
                    assert_eq!(cols.iter().sum::<i32>(), scaled);
                    assert!(cols.iter().all(|size| *size >= scale(120, dpi)));
                }
            }
        }
    }
}
