//! Channel setup stays local to the selected contact until Save.
use super::*;
use settings::ChannelChange;
use std::{
    os::windows::process::CommandExt,
    process::Command,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
};
use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;

#[derive(Clone)]
pub(super) enum Event {
    Add(Platform),
    Pending(usize),
    Delete,
    Select(String),
    Cancel,
    ILink,
    Poll,
    Wechat,
    Contact(usize),
    ConfirmWechat,
}

enum ScanEvent {
    Qr(Vec<u8>),
    Done(Result<String>),
}

struct Scan {
    events: mpsc::Receiver<ScanEvent>,
    cancel: Arc<AtomicBool>,
    image: Option<EncodedImage>,
}

impl Drop for Scan {
    fn drop(&mut self) {
        self.cancel.store(true, Ordering::Release);
    }
}

#[derive(Default)]
pub(super) struct Enrollment {
    pub pending: Option<usize>,
    scan: Option<Scan>,
    wechat: Option<WechatForm>,
}

#[derive(Default)]
struct WechatForm {
    contacts: Vec<(String, String)>,
    selected: Option<usize>,
    avatar: Option<EncodedImage>,
    loading: Option<mpsc::Receiver<Option<EncodedImage>>>,
}

impl WechatForm {
    fn current(&self) -> Option<&(String, String)> {
        self.contacts.get(self.selected?)
    }
    fn select(&mut self, index: usize, python: PathBuf, state: PathBuf) {
        let Some((id, _)) = self.contacts.get(index) else {
            return;
        };
        let id = id.clone();
        let (send, receive) = mpsc::channel();
        self.selected = Some(index);
        self.avatar = None;
        // Replacing the receiver discards late results from a previous selection.
        self.loading = Some(receive);
        std::thread::spawn(move || {
            let _ = send.send(avatars::contact(&python, &state, &id));
        });
    }
    fn poll(&mut self) {
        let Some(rx) = &self.loading else { return };
        match rx.try_recv() {
            Ok(image) => self.avatar = image,
            Err(mpsc::TryRecvError::Empty) => return,
            Err(mpsc::TryRecvError::Disconnected) => (),
        }
        self.loading = None;
    }
}

impl Enrollment {
    pub fn active(&self) -> bool {
        self.scanning() || self.wechat.is_some()
    }

    pub fn loading_avatar(&self) -> bool {
        self.wechat
            .as_ref()
            .is_some_and(|form| form.loading.is_some())
    }

    pub fn scanning(&self) -> bool {
        self.scan.is_some()
    }
}

fn contact_list(python: &Path, cfg: &Config, is_group: bool) -> Vec<(String, String)> {
    if !cfg.wechat.is_configured() {
        return vec![];
    }
    let account = cfg.wechat.account.as_str();
    Command::new(python)
        .creation_flags(CREATE_NO_WINDOW)
        .args([
            "-I",
            "-B",
            "-S",
            "-c",
            include_str!("../../../python/panel_contacts.py"),
        ])
        .arg(&cfg.state_dir)
        .arg(account)
        .arg(if is_group { "group" } else { "person" })
        .output()
        .ok()
        .filter(|v| v.status.success())
        .and_then(|v| serde_json::from_slice::<Vec<(String, String)>>(&v.stdout).ok())
        .unwrap_or_default()
        .into_iter()
        .filter(|(id, _)| cfg.channel(id).is_none())
        .collect()
}

impl Panel {
    pub(super) fn contact(&self) -> &Contact {
        let id = self.selected_id().unwrap_or_default();
        let cfg = &self.settings.as_ref().unwrap().config;
        cfg.channel(id)
            .map(|(c, _)| c)
            .or_else(|| cfg.contact(id))
            .unwrap()
    }

    pub(super) fn pending(&self) -> Option<&settings::PendingChannel> {
        self.settings
            .as_ref()?
            .pending_channels
            .get(self.enrollment.pending?)
    }

    pub(super) fn pending_for_contact(
        &self,
    ) -> impl Iterator<Item = (usize, &settings::PendingChannel)> {
        let owner_id = self.contact().id.as_str();
        self.settings
            .as_ref()
            .unwrap()
            .pending_channels
            .iter()
            .enumerate()
            .filter(move |(_, p)| p.owner == owner_id)
    }

    pub(super) fn stage_channel(&mut self, channel_id: String) -> Result<()> {
        let pending = self.enrollment.pending.context("请用「＋」新增渠道")?;
        let contact_id = self.contact().id.clone();
        self.settings.as_mut().unwrap().channel_change = Some(ChannelChange::Add {
            contact_id,
            channel_id,
            pending,
        });
        self.enrollment.scan = None;
        self.enrollment.wechat = None;
        Ok(())
    }

    pub(super) fn channel_event(&mut self, event: Event) -> Result<()> {
        let current_id = self.selected_id().unwrap_or_default().to_owned();
        let cfg = &self.settings.as_ref().unwrap().config;
        let Some(contact) = cfg
            .channel(&current_id)
            .map(|(c, _)| c)
            .or_else(|| cfg.contact(&current_id))
        else {
            return Ok(());
        };
        if contact.is_group()
            && !contact.channels.is_empty()
            && !matches!(event, Event::Select(_))
        {
            return Ok(());
        }
        let contact_id = contact.id.clone();
        let has_enrolled = !contact.channels.is_empty();
        self.status.clear();
        match event {
            Event::Select(channel_id) => {
                if self
                    .settings
                    .as_ref()
                    .unwrap()
                    .config
                    .channel(&channel_id)
                    .is_some_and(|(c, _)| c.id == contact_id)
                {
                    self.enrollment = Default::default();
                    self.selected = channel_id;
                    self.editing_name = false;
                    self.preview = false;
                }
            }
            Event::Add(platform) => {
                let existing = self
                    .pending_for_contact()
                    .find(|(_, p)| p.platform == platform)
                    .map(|(i, _)| i);
                let index = if let Some(i) = existing {
                    i
                } else {
                    let target = if platform.can_merge(false) {
                        self.contact()
                            .material_targets()
                            .into_iter()
                            .next()
                            .map(|p| p.0)
                            .unwrap_or_default()
                    } else {
                        String::new()
                    };
                    let slots = &mut self.settings.as_mut().unwrap().pending_channels;
                    slots.push(settings::PendingChannel {
                        owner: contact_id,
                        platform,
                        edit: Channel::pending(platform, target),
                    });
                    slots.len() - 1
                };
                self.enrollment = Enrollment {
                    pending: Some(index),
                    ..Default::default()
                };
                self.preview = false;
            }
            Event::Pending(index) => {
                if self.pending_for_contact().any(|(i, _)| i == index) {
                    self.enrollment = Enrollment {
                        pending: Some(index),
                        ..Default::default()
                    };
                    self.preview = false;
                }
            }
            Event::Delete => {
                let settings = self.settings.as_mut().unwrap();
                if let Some(index) = self.enrollment.pending {
                    settings.pending_channels.remove(index);
                    if !has_enrolled
                        && !settings
                            .pending_channels
                            .iter()
                            .any(|p| p.owner == contact_id)
                    {
                        settings.config.contacts.retain(|c| c.id != contact_id);
                        self.ensure_visible();
                    }
                } else if has_enrolled {
                    settings.channel_change = Some(ChannelChange::Delete {
                        contact_id,
                        channel_id: current_id,
                    });
                } else {
                    settings.pending_channels.retain(|p| p.owner != contact_id);
                    settings.config.contacts.retain(|c| c.id != contact_id);
                    self.ensure_visible();
                }
                self.enrollment = Default::default();
                self.preview = false;
            }
            Event::Cancel => {
                self.enrollment.wechat = None;
                self.enrollment.scan = None;
            }
            Event::ILink | Event::Wechat if self.pending().is_none() => {}
            Event::ILink => {
                let cfg = self.config.as_ref().unwrap();
                let state = cfg.state_dir.clone();
                let registered: Vec<_> = cfg
                    .all_channels()
                    .filter(|(_, ch)| ch.platform == Platform::ILink)
                    .map(|(_, ch)| ch.id.clone())
                    .collect();
                let (send, events) = mpsc::channel();
                let cancel = Arc::new(AtomicBool::new(false));
                self.enrollment.scan = Some(Scan {
                    events,
                    cancel: cancel.clone(),
                    image: None,
                });
                std::thread::spawn(move || {
                    let result = bridge::pair::scan_ilink(
                        &state,
                        |bytes| {
                            let _ = send.send(ScanEvent::Qr(bytes));
                        },
                        &cancel,
                        |id| {
                            anyhow::ensure!(
                                !registered.iter().any(|v| v == id),
                                "此入口已接入，请勿重复添加"
                            );
                            Ok(())
                        },
                    );
                    let _ = send.send(ScanEvent::Done(result));
                });
            }
            Event::Poll => {
                if let Some(form) = self.enrollment.wechat.as_mut() {
                    form.poll();
                    return Ok(());
                }
                let Some(scan) = self.enrollment.scan.as_mut() else {
                    return Ok(());
                };
                match scan.events.try_recv() {
                    Ok(ScanEvent::Qr(bytes)) => scan.image = Some(EncodedImage::new(bytes)),
                    Ok(ScanEvent::Done(result)) => {
                        self.enrollment.scan = None;
                        self.stage_channel(result?)?;
                    }
                    Err(mpsc::TryRecvError::Empty) => (),
                    Err(mpsc::TryRecvError::Disconnected) => {
                        self.enrollment.scan = None;
                        bail!("扫码已中止");
                    }
                }
            }
            Event::Wechat => {
                let is_group = self.contact().is_group();
                if !is_group {
                    anyhow::ensure!(
                        !self.contact().material_targets().is_empty(),
                        "请先接入本人的 iLink 聊天"
                    );
                }
                let contacts =
                    contact_list(&self.runtime()?.python, self.config.as_ref().unwrap(), is_group);
                self.enrollment.wechat = Some(WechatForm {
                    contacts,
                    ..Default::default()
                });
            }
            Event::Contact(index) => {
                let python = self.runtime()?.python.clone();
                let state = self.config.as_ref().unwrap().state_dir.clone();
                if let Some(form) = &mut self.enrollment.wechat {
                    form.select(index, python, state);
                }
            }
            Event::ConfirmWechat => {
                let is_group = self.contact().is_group();
                let (id, picked_name) = self
                    .enrollment
                    .wechat
                    .as_ref()
                    .and_then(WechatForm::current)
                    .cloned()
                    .context(if is_group {
                        "请选择微信群聊"
                    } else {
                        "请选择微信联系人"
                    })?;
                if is_group
                    && !picked_name.trim().is_empty()
                    && self.contact().name.starts_with("新群聊")
                {
                    let contact_id = self.contact().id.clone();
                    if let Some(contact) = self
                        .settings
                        .as_mut()
                        .and_then(|s| s.config.contact_mut(&contact_id))
                    {
                        contact.name = picked_name;
                    }
                }
                self.stage_channel(id)?;
            }
        }
        Ok(())
    }

    pub(super) fn deletion_view(&self) -> Option<View> {
        let settings = self.settings.as_ref()?;
        let ChannelChange::Delete { channel_id, .. } = settings.channel_change.as_ref()? else {
            return None;
        };
        let contact = self.contact();
        Some(
            StackPanel::new()
                .spacing(8.)
                .children((
                    title(format!(
                        "将删除「{}」",
                        contact.channel_title(channel_id)
                    )),
                    description(if contact.channels.len() == 1 {
                        "这是最后一个渠道。保存后此人将从列表移除，历史会话和本地登录文件保留。"
                    } else {
                        "保存后移除此渠道，历史会话和本地登录文件保留。"
                    }),
                ))
                .into(),
        )
    }

    pub(super) fn connection_form(&self, ctx: &ViewContext<Self>) -> Option<View> {
        let cancel = action("取消", ctx, Action::Link(Event::Cancel));
        if let Some(scan) = &self.enrollment.scan {
            let Some(qr) = &scan.image else {
                return Some(
                    row()
                        .children((description("正在获取二维码…"), cancel))
                        .into(),
                );
            };
            return Some(
                Grid::new()
                    .columns([AUTO, FILL])
                    .column_spacing(16.)
                    .children((
                        Image::new()
                            .source_data(qr.clone())
                            .width(224.)
                            .height(224.),
                        StackPanel::new()
                            .grid_column(1)
                            .spacing(12.)
                            .vertical_alignment(VerticalAlignment::Center)
                            .children((
                                description("请使用本人微信扫码确认，等待首次同步完成。"),
                                cancel,
                            )),
                    ))
                    .into(),
            );
        }
        let form = self.enrollment.wechat.as_ref()?;
        let is_group = self.contact().is_group();
        let selected = form.selected;
        let name = form.current().map_or("", |(_, name)| name.as_str());
        let portrait = Border::new()
            .width(72.)
            .height(72.)
            .vertical_alignment(VerticalAlignment::Center)
            .automation_name(if name.is_empty() {
                if is_group { "群聊头像" } else { "联系人头像" }.into()
            } else {
                format!("{name}的头像")
            })
            .content(directory::portrait(form.avatar.as_ref(), name, 72.));
        let picker = ComboBox::new()
            .automation_name(if is_group { "微信群聊" } else { "微信联系人" })
            .placeholder_text(if form.contacts.is_empty() {
                if is_group {
                    "暂无可接入的微信群聊（也可返回手动输入群 ID）"
                } else {
                    "暂无可接入的微信联系人"
                }
            } else if is_group {
                "选择微信群聊"
            } else {
                "选择微信联系人"
            })
            .is_enabled(!form.contacts.is_empty())
            .horizontal_alignment(HorizontalAlignment::Stretch)
            .items_source(form.contacts.iter().enumerate().map(|(i, (id, name))| {
                let duplicate = form.contacts.get(i + 1).is_some_and(|v| v.1 == *name)
                    || (i > 0 && form.contacts[i - 1].1 == *name);
                if duplicate {
                    format!("{name} · {id}")
                } else {
                    name.clone()
                }
            }))
            .selected_index(selected)
            .on_selection_changed(ctx.callback(move |i: Option<usize>| match i {
                Some(i) if Some(i) != selected => Action::Link(Event::Contact(i)),
                _ => Action::Ignore,
            }));
        let confirm = action(
            if is_group { "确认接入" } else { "确认绑定" },
            ctx,
            Action::Link(Event::ConfirmWechat),
        )
        .style(ButtonStyle::Accent)
        .is_enabled(selected.is_some())
        .horizontal_alignment(HorizontalAlignment::Stretch);
        let buttons = Grid::new()
            .columns([FILL, FILL])
            .column_spacing(8.)
            .children((
                confirm,
                cancel
                    .grid_column(1)
                    .horizontal_alignment(HorizontalAlignment::Stretch),
            ));
        Some(
            Grid::new()
                .columns([AUTO, FILL])
                .column_spacing(16.)
                .children((
                    portrait,
                    StackPanel::new()
                        .grid_column(1)
                        .spacing(8.)
                        .children((picker, buttons)),
                ))
                .into(),
        )
    }
}
