//! Match configured WeChat sources to the existing local avatar cache.
use bridge::config::{Config, SourceKind};
use std::{
    collections::HashMap, fs, os::windows::process::CommandExt, path::Path, process::Command,
};
use windows_reactor::EncodedImage;
use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;

pub(super) fn load(python: &Path, cfg: &Config) -> HashMap<usize, EncodedImage> {
    let contacts = cfg
        .sources
        .iter()
        .enumerate()
        .filter(|(_, s)| matches!(s.kind(), SourceKind::Personal | SourceKind::WeChatGroup))
        .map(|(i, s)| (s.id.as_str(), i))
        .collect::<HashMap<_, _>>();
    if contacts.is_empty() || !cfg.state_dir.join("avatars").is_dir() {
        return HashMap::new();
    }

    let keys = keys(python, &cfg.state_dir, "cached", contacts.keys().copied());
    contacts
        .into_iter()
        .filter_map(|(id, index)| Some((index, image(&cfg.state_dir, keys.get(id)?)?)))
        .collect()
}

/// Run on the selector's worker thread, only after choosing a contact.
pub(super) fn contact(python: &Path, state_dir: &Path, id: &str) -> Option<EncodedImage> {
    let keys = keys(python, state_dir, "selected", [id]);
    image(state_dir, keys.get(id)?)
}

fn image(state_dir: &Path, key: &str) -> Option<EncodedImage> {
    let bytes = fs::read(state_dir.join("avatars").join(key)).ok()?;
    imagesize::blob_size(&bytes).ok()?;
    Some(EncodedImage::new(bytes))
}

fn keys<'a>(
    python: &Path,
    state_dir: &Path,
    mode: &str,
    contacts: impl IntoIterator<Item = &'a str>,
) -> HashMap<String, String> {
    Command::new(python)
        .creation_flags(CREATE_NO_WINDOW)
        .args([
            "-I",
            "-B",
            "-S",
            "-c",
            include_str!("../../../python/panel_avatars.py"),
        ])
        .arg(state_dir)
        .arg(mode)
        .args(contacts)
        .output()
        .ok()
        .filter(|out| out.status.success())
        .and_then(|out| serde_json::from_slice::<HashMap<String, String>>(&out.stdout).ok())
        .unwrap_or_default()
}
