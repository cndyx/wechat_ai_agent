//! Runtime log viewer page ("运行日志").
use super::*;
use std::{
    fs,
    io::{Read, Seek, SeekFrom},
};

const LOG_FILES: [&str; 4] = [
    "Bridge 2.0 运行日志",
    "relay.log",
    "relay.stderr.log",
    "relay.stdout.log",
];

fn problem(line: &str) -> bool {
    [
        "ERROR",
        "WARN",
        "失败",
        "异常",
        "错误",
        "超时",
        "未完成",
        "重连",
        "未发送",
        "停止",
        "Error:",
        "panic",
    ]
    .iter()
    .any(|x| line.contains(x))
}

impl Panel {
    pub(crate) fn read_logs(&mut self) -> Result<()> {
        self.log_path = if self.log_index == 0 {
            self.snap.log_path.clone()
        } else {
            self.config
                .as_ref()
                .map(|c| c.state_dir.join(LOG_FILES[self.log_index]))
        };
        self.log = String::new();
        if self.log_index == 0 {
            self.log.clone_from(&self.snap.log);
        } else if let Some(p) = &self.log_path
            && p.is_file()
        {
            let mut file = fs::File::open(p)?;
            file.seek(SeekFrom::Start(
                file.metadata()?.len().saturating_sub(40960),
            ))?;
            let mut buf = vec![];
            file.read_to_end(&mut buf)?;
            self.log = String::from_utf8_lossy(&buf).into_owned();
        }
        Ok(())
    }

    pub(crate) fn logs(&self, ctx: &ViewContext<Self>) -> View {
        let filter = self.search.trim().to_lowercase();
        let rows = self
            .log
            .lines()
            .rev()
            .filter(|s| (!self.errors_only || problem(s)) && s.to_lowercase().contains(&filter))
            .collect::<Vec<_>>();
        let text = if rows.is_empty() {
            "暂无匹配日志".to_owned()
        } else {
            rows.join("\n")
        };
        let controls = Grid::new()
            .columns([GridLength::Pixel(200.), FILL, AUTO])
            .column_spacing(12.)
            .children((
                ComboBox::new()
                    .items_source(LOG_FILES)
                    .selected_index(self.log_index)
                    .horizontal_alignment(HorizontalAlignment::Stretch)
                    .automation_name("日志文件")
                    .on_selection_changed(ctx.callback(|idx: Option<usize>| {
                        idx.map(Action::LogFile).unwrap_or(Action::Ignore)
                    })),
                TextBox::new()
                    .grid_column(1)
                    .automation_name("搜索日志")
                    .text(&self.search)
                    .placeholder_text("搜索联系人、任务编号或错误信息")
                    .on_text_changed(ctx.callback(Action::Search)),
                CheckBox::new()
                    .grid_column(2)
                    .is_checked(self.errors_only)
                    .content("仅看异常".to_owned())
                    .on_click(ctx.message(Action::FilterErrors)),
            ));
        let name = self
            .log_path
            .as_ref()
            .and_then(|p| p.file_name())
            .unwrap_or_default()
            .to_string_lossy();
        Grid::new()
            .rows([AUTO, AUTO, FILL])
            .row_spacing(9.)
            .children((
                controls,
                description(format!("{name}  ·  {} 行，最新在上", rows.len())).grid_row(1),
                text_area(&text, "日志内容").grid_row(2),
            ))
            .into()
    }
}
