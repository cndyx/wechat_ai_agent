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
    Add(ChannelType),
    Pending(usize),
    Delete,
    Select(usize),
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

fn contact_list(python: &Path, cfg: &Config) -> Vec<(String, String)> {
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
        .arg(&cfg.account)
        .output()
        .ok()
        .filter(|v| v.status.success())
        .and_then(|v| serde_json::from_slice::<Vec<(String, String)>>(&v.stdout).ok())
        .unwrap_or_default()
        .into_iter()
        .filter(|(id, _)| cfg.source(id).is_none())
        .collect()
}

impl Panel {
    pub(super) fn contact(&self) -> &Contact {
        self.settings
            .as_ref()
            .unwrap()
            .contacts
            .iter()
            .find(|c| c.contains(self.selected))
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
        let contact = self.contact();
        self.settings
            .as_ref()
            .unwrap()
            .pending_channels
            .iter()
            .enumerate()
            .filter(move |(_, p)| contact.channels.iter().any(|c| c.channel_id == p.owner))
    }

    pub(super) fn stage_channel(&mut self, id: String) -> Result<()> {
        let pending = self.enrollment.pending.context("请用「＋」新增渠道")?;
        let members = self.contact().channels.iter().map(|c| c.index).collect();
        self.settings.as_mut().unwrap().channel_change = Some(ChannelChange::Add {
            members,
            id,
            pending,
        });
        self.enrollment.scan = None;
        self.enrollment.wechat = None;
        Ok(())
    }

    pub(super) fn channel_event(&mut self, event: Event) -> Result<()> {
        let Some(contact) = self
            .settings
            .as_ref()
            .unwrap()
            .contacts
            .iter()
            .find(|c| c.contains(self.selected))
        else {
            return Ok(());
        };
        if contact.is_group && !matches!(event, Event::Select(_)) {
            return Ok(());
        }
        self.status.clear();
        match event {
            Event::Select(index) => {
                if contact.contains(index) {
                    self.enrollment = Default::default();
                    self.selected = index;
                    self.editing_name = false;
                    self.preview = false;
                }
            }
            Event::Add(kind) => {
                let existing = self
                    .pending_for_contact()
                    .find(|(_, p)| p.edit.channel_type == kind)
                    .map(|(i, _)| i);
                let index = if let Some(i) = existing {
                    i
                } else {
                    let owner = self.contact().channels[0].channel_id.clone();
                    let target = if kind.can_merge(false) {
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
                        owner,
                        edit: Channel::pending(kind, target, self.config.as_ref().unwrap()),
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
                } else {
                    settings.channel_change = Some(ChannelChange::Delete(self.selected));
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
                    .sources
                    .iter()
                    .filter(|s| s.kind() == SourceKind::ILink)
                    .map(|s| s.id.clone())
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
                anyhow::ensure!(
                    !self.contact().material_targets().is_empty(),
                    "请先接入本人的 iLink 聊天"
                );
                let contacts = contact_list(&self.runtime()?.python, self.config.as_ref().unwrap());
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
                let (id, _) = self
                    .enrollment
                    .wechat
                    .as_ref()
                    .and_then(WechatForm::current)
                    .context("请选择微信联系人")?;
                self.stage_channel(id.clone())?;
            }
        }
        Ok(())
    }

    pub(super) fn deletion_view(&self) -> Option<View> {
        let change = &self.settings.as_ref()?.channel_change;
        let ChannelChange::Delete(i) = change.as_ref()? else {
            return None;
        };
        Some(
            StackPanel::new()
                .spacing(8.)
                .children((
                    title(format!("将删除「{}」", self.contact().channel_title(*i))),
                    description(if self.contact().channels.len() == 1 {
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
        let selected = form.selected;
        let name = form.current().map_or("", |(_, name)| name.as_str());
        let portrait = Border::new()
            .width(72.)
            .height(72.)
            .vertical_alignment(VerticalAlignment::Center)
            .automation_name(if name.is_empty() {
                "联系人头像".into()
            } else {
                format!("{name}的头像")
            })
            .content(directory::portrait(form.avatar.as_ref(), name, 72.));
        let picker = ComboBox::new()
            .automation_name("微信联系人")
            .placeholder_text(if form.contacts.is_empty() {
                "暂无可接入的微信联系人"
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
        let confirm = action("确认绑定", ctx, Action::Link(Event::ConfirmWechat))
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
