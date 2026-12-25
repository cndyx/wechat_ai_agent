use anyhow::{Context, Result};
use bridge::{
    config::Config,
    message::{Message, MessageItem},
    model::Platform,
    service::{Effect, Service},
    state::State,
    wechat::Listener,
};
use std::{
    fs,
    path::Path,
    time::{Duration, Instant},
};

fn next(listener: &Listener) -> Result<Message> {
    let start = Instant::now();
    while start.elapsed() < Duration::from_secs(5) {
        if let Some(msg) = listener.try_recv()? {
            return Ok(msg);
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    anyhow::bail!("模拟微信事件超时")
}

#[test]
fn only_ilink_does_not_start_python() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let mut cfg = Config::parse(include_str!("fixtures/demo.yaml"), dir.path())?;
    for contact in &mut cfg.contacts {
        contact.channels.retain(|ch| ch.platform == Platform::ILink);
    }
    let missing = dir.path().join("missing");
    assert!(Listener::start(&missing, &missing, &cfg)?.is_none());
    Ok(())
}

#[test]
#[ignore = "Set BRIDGE_TEST_PYTHON to run the mock SDK process"]
fn python_callbacks_keep_personal_materials_separate_from_group_requests() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let mut cfg = Config::parse(include_str!("fixtures/demo.yaml"), dir.path())?;
    cfg.wechat.account = "wxid_fixture_host_1234".into();
    let python = std::env::var_os("BRIDGE_TEST_PYTHON").context("BRIDGE_TEST_PYTHON")?;
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/mock_wechat.py");
    let listener = Listener::start(Path::new(&python), &script, &cfg)?.unwrap();
    let mut service = Service::new(cfg, State::default())?;
    let text = next(&listener)?;
    assert!(text.body().contains("青松"));
    assert!(service.ingest(text, 1001)?.is_empty());
    let file = next(&listener)?;
    assert!(
        matches!(&file.items[..], [MessageItem::WechatFile{pending:true, display_name}] if display_name=="图纸.pdf")
    );
    assert!(service.ingest(file, 1002)?.is_empty());
    let image = next(&listener)?;
    let image_path = dir
        .path()
        .join("state/media")
        .join(&image.id)
        .join("photo_h.jpg");
    assert!(image_path.is_file());
    assert!(
        matches!(&image.items[..], [MessageItem::Image {quality, path}]
        if quality == "原图" && Path::new(path) == image_path)
    );
    assert!(service.ingest(image, 1003)?.is_empty());
    let contract = next(&listener)?;
    assert!(
        matches!(&contract.items[..], [MessageItem::File {display_name, path}]
        if display_name == "原始合同.pdf" && path.ends_with("local.pdf") && Path::new(path).is_file())
    );
    assert!(service.ingest(contract, 1004)?.is_empty());
    let forward = next(&listener)?;
    assert!(
        matches!(&forward.items[..], [MessageItem::ForwardRecord {lines, ..}] if lines.len() == 2)
    );
    assert!(service.ingest(forward, 1005)?.is_empty());
    let group_photo = next(&listener)?;
    assert!(
        matches!(&group_photo.items[..], [MessageItem::Image { quality,.. }] if quality=="普通图")
    );
    assert!(service.ingest(group_photo, 1006)?.is_empty());
    assert!(service.ingest(next(&listener)?, 1007)?.is_empty());
    let group = next(&listener)?;
    assert!(listener.try_recv()?.is_none());
    drop(listener);
    assert_eq!(
        fs::read_to_string(dir.path().join("state/database-cache/closed"))?,
        "wxid_fixture_host_1234"
    );
    let effects = service.ingest(group, 1008)?;
    let [Effect::Start { run, input }] = effects.as_slice() else {
        panic!("missing group run")
    };
    assert_eq!(run.reply_to, "ilink:demo:peer");
    assert!(input.prompt.contains("复核群内资料") && !input.prompt.contains("青松"));
    assert!(input.prompt.contains("群资料.docx") && input.prompt.contains("group.docx"));
    assert_eq!(input.images.len(), 1);
    assert!(input.images[0].ends_with("photo.jpg"));
    let request = Message::text("request", "ilink:demo:peer", "peer", "核对传入的样本");
    let effects = service.ingest(request, 1009)?;
    let [Effect::Start { input, .. }] = effects.as_slice() else {
        panic!("missing personal run")
    };
    assert!(input.prompt.contains("青松") && input.prompt.contains("图纸.pdf"));
    assert!(input.prompt.contains("原始合同.pdf") && input.prompt.contains("local.pdf"));
    assert!(input.prompt.contains("合并转发正文") && input.prompt.contains("配件表.xlsx"));
    assert!(!input.prompt.contains("群资料.docx") && !input.prompt.contains("private"));
    assert_eq!(input.images.len(), 1);
    assert_eq!(Path::new(&input.images[0]), image_path);
    Ok(())
}

#[test]
#[ignore = "Set BRIDGE_TEST_PYTHON to run the mock SDK process"]
fn background_worker_distinguishes_idle_and_disconnected() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let cfg = Config::parse(include_str!("fixtures/demo.yaml"), dir.path())?;
    let python = std::env::var_os("BRIDGE_TEST_PYTHON").context("BRIDGE_TEST_PYTHON")?;
    let script = dir.path().join("end.py");
    fs::write(&script, "import sys\nsys.stdin.readline()\n")?;
    let listener = Listener::start(Path::new(&python), &script, &cfg)?.unwrap();
    assert!(next(&listener).unwrap_err().to_string().contains("已退出"));
    Ok(())
}

#[test]
#[ignore = "Set BRIDGE_TEST_PYTHON to run the mock SDK process"]
fn refresh_only_upgrades_this_batch_and_does_not_consume_new_events() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let cfg = Config::parse(
        r#"
wechat:
  account: wxid_fixture_host
contacts:
  - id: sample
    name: Sample
    channels:
      - {id: wxid_refresh, platform: wechat}
"#,
        dir.path(),
    )?;
    let python = std::env::var_os("BRIDGE_TEST_PYTHON").context("BRIDGE_TEST_PYTHON")?;
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/mock_wechat.py");
    let mut listener = Listener::start(Path::new(&python), &script, &cfg)?.unwrap();
    let mut photo = next(&listener)?;
    let mut ordinary = next(&listener)?;
    let mut file = next(&listener)?;
    let mut other = next(&listener)?;
    let mut stalled = next(&listener)?;
    let mut missing = next(&listener)?;
    assert!(matches!(&photo.items[0], MessageItem::Image{quality,..} if quality == "缩略图"));
    assert!(matches!(
        &file.items[0],
        MessageItem::WechatFile { pending: true, .. }
    ));
    assert!(matches!(&missing.items[0], MessageItem::Unavailable { .. }));
    let unchanged = ordinary.clone();
    listener.refresh(&mut [&mut photo, &mut ordinary, &mut file])?;
    assert_eq!(next(&listener)?.body(), "刷新时到达");
    assert!(matches!(&photo.items[0], MessageItem::Image{quality,path}
        if quality=="原图" && path.ends_with("9_h.jpg")));
    assert_eq!(ordinary, unchanged);
    assert!(matches!(&file.items[0],MessageItem::File{display_name,path}
        if display_name=="新文件.pdf" && path.ends_with("11.pdf")));
    listener.refresh(&mut [&mut other, &mut missing])?;
    assert!(matches!(&other.items[0], MessageItem::Image{quality,path}
        if quality=="普通图" && path.ends_with("12.jpg")));
    assert!(matches!(&missing.items[0], MessageItem::Image{path,..} if path.ends_with("14.jpg")));
    let original = stalled.clone();
    let start = Instant::now();
    listener.refresh(&mut [&mut stalled])?;
    listener.refresh(&mut [&mut stalled])?;
    assert!(start.elapsed() < Duration::from_millis(900));
    assert_eq!(stalled, original);
    Ok(())
}
