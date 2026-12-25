#[path = "common/ilink.rs"]
pub mod ilink_mock;

use base64::{Engine, engine::general_purpose::STANDARD};
use bridge::{
    delivery::{ImageDedup, Status},
    ilink::{Client, account_id},
    message::MessageItem,
};
use ilink_mock::{Reply, inbound, incoming_file, login, mock, mock_media};
use serde_json::{Value, json};
use std::{fs, time::Duration};
use tempfile::tempdir;

fn png() -> Vec<u8> {
    STANDARD.decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/aV8AAAAASUVORK5CYII=").unwrap()
}

#[test]
fn downloads_mixed_items_in_place_without_using_remote_paths() -> anyhow::Result<()> {
    let dir = tempdir()?;
    let bytes = vec![0x17; 256 * 1024 + 13];
    let (file, file_data) = incoming_file(1, r"../../C:\outside\图纸.pdf", &bytes);
    let (_, picture_data) = incoming_file(2, "", &png());
    let (_, video_data) = incoming_file(3, "", b"sample video");
    let mut raw = inbound(11, "核对");
    raw["item_list"] = json!([
        raw["item_list"][0],
        file["item_list"][0],
        {"type":2,"image_item":{"aeskey":hex::encode([0x42;16]),"media":{"encrypt_query_param":"second"}}},
        {"type":5,"video_item":{"media":{"aes_key":STANDARD.encode(hex::encode([0x42;16])),"encrypt_query_param":"third"}}}
    ]);
    let (login, calls) = mock_media(|_| {
        vec![
            Reply::Json(200, json!({"msgs":[raw,raw]})),
            file_data,
            picture_data,
            video_data,
        ]
    });
    let mut client = Client::new(&account_id("demo-bot"), login, dir.path())?;
    let batch = client.poll()?;
    assert_eq!(batch.len(), 1);
    let message = &batch[0].0;
    assert_eq!(message.body(), "核对");
    assert_eq!(message.attachment_count(), 3, "{:?}", message.items);
    for (i, expected_name, expected_data) in [
        (1, "图纸.pdf", bytes),
        (2, "image.png", png()),
        (3, "video.mp4", b"sample video".to_vec()),
    ] {
        let path = match &message.items[i] {
            MessageItem::Image { path, .. } => path,
            MessageItem::File { display_name, path } => {
                assert_eq!(display_name, expected_name);
                path
            }
            _ => panic!("expected local media"),
        };
        let local = std::path::Path::new(path);
        assert!(local.starts_with(dir.path().join("media")) && local.ends_with(expected_name));
        assert_eq!(fs::read(path)?, expected_data);
    }
    let calls: Vec<_> = calls.into_iter().collect();
    assert_eq!(calls.len(), 4);
    for call in &calls[1..] {
        assert!(
            call.request
                .starts_with("GET /c2c/download?encrypted_query_param=")
        );
        assert!(!call.headers.contains_key("authorization"));
    }
    assert!(
        calls[1].request.contains("a%2B%2F%3D"),
        "{}",
        calls[1].request
    );
    Ok(())
}

#[test]
fn failed_downloads_preserve_text_and_do_not_leave_partial_files() -> anyhow::Result<()> {
    let dir = tempdir()?;
    let (file, _) = incoming_file(44, "private.pdf", b"unused");
    let mut raw = inbound(55, "正文");
    let item = &file["item_list"][0];
    raw["item_list"] = json!([raw["item_list"][0], item, item, item]);
    let (login, _calls) = mock_media(|_| {
        vec![
            Reply::Json(200, json!({"msgs":[raw]})),
            Reply::Oversized,
            Reply::Download(vec![1; 256 * 1024 + 1]),
            Reply::Json(403, json!({"errmsg":"private"})),
        ]
    });
    let mut client = Client::new(&account_id("demo-bot"), login, dir.path())?;
    let result = client.poll()?;
    let msg = &result[0].0;
    assert_eq!(msg.body(), "正文");
    assert_eq!(msg.attachment_count(), 0);
    let view = serde_json::to_string(msg)?;
    assert!(view.contains("500 MiB") && view.contains("下载失败") && !view.contains("private"));
    for event in fs::read_dir(dir.path().join("media"))? {
        for sub in fs::read_dir(event?.path())? {
            assert_eq!(fs::read_dir(sub?.path())?.count(), 0);
        }
    }
    Ok(())
}

#[test]
fn upload_uses_the_announced_digest_size_and_key_without_sending_auth_to_cdn() -> anyhow::Result<()>
{
    use aes::{
        Aes128,
        cipher::{BlockDecryptMut, KeyInit, block_padding::Pkcs7},
    };
    use md5::{Digest, Md5};
    for full in [true, false] {
        let dir = tempdir()?;
        let path = dir.path().join("对账单.pdf");
        let bytes = vec![41; 256 * 1024 + 16];
        fs::write(&path, &bytes)?;
        let (login, calls) = mock_media(|origin| {
            vec![
                Reply::Json(
                    200,
                    if full {
                        json!({"upload_full_url":format!("{origin}/upload?signature=123")})
                    } else {
                        json!({"upload_param":"a+/="})
                    },
                ),
                Reply::Upload("download-ref"),
                Reply::Json(200, json!({"ret":0})),
            ]
        });
        let client = Client::new(&account_id("demo-bot"), login, dir.path())?;
        assert!(client.send_file(&path, None).is_err());
        assert_eq!(
            client.send_file(&path, Some("context"))?.status,
            Status::Sent
        );
        let mut calls: Vec<_> = calls.into_iter().collect();
        let [request, cdn, send] = calls.as_mut_slice() else {
            panic!("expected three requests")
        };
        assert!(request.request.starts_with("POST /ilink/bot/getuploadurl "));
        assert_eq!(request.body["rawfilemd5"], hex::encode(Md5::digest(&bytes)));
        assert_eq!(request.body["media_type"], 3);
        assert_eq!(request.body["rawsize"], bytes.len());
        assert_eq!(request.body["filesize"], bytes.len() + 16);
        assert_eq!(cdn.bytes.len(), bytes.len() + 16);
        assert!(!cdn.headers.contains_key("authorization"));
        assert_eq!(cdn.headers["content-type"], "application/octet-stream");
        if full {
            assert!(cdn.request.contains("/upload?signature=123"));
        } else {
            assert!(
                cdn.request
                    .contains("/c2c/upload?encrypted_query_param=a%2B%2F%3D&filekey=")
            );
        }
        let key = request.body["aeskey"].as_str().unwrap();
        let decoder = ecb::Decryptor::<Aes128>::new_from_slice(&hex::decode(key)?).unwrap();
        assert_eq!(
            decoder.decrypt_padded_mut::<Pkcs7>(&mut cdn.bytes).unwrap(),
            bytes
        );
        let msg = &send.body["msg"];
        assert_eq!(msg["context_token"], "context");
        let item = &msg["item_list"][0];
        assert_eq!(item["type"], 4);
        assert_eq!(item["file_item"]["file_name"], "对账单.pdf");
        assert_eq!(item["file_item"]["len"], bytes.len().to_string());
        assert_eq!(item["file_item"]["media"]["aes_key"], STANDARD.encode(key));
        assert_eq!(
            item["file_item"]["media"]["encrypt_query_param"],
            "download-ref"
        );
    }
    Ok(())
}

#[test]
fn image_dedup_only_after_business_success_and_upload_errors_stop_before_send() -> anyhow::Result<()>
{
    let dir = tempdir()?;
    let photo = dir.path().join("photo.png");
    let copy = dir.path().join("copy.jpg");
    fs::write(&photo, png())?;
    fs::copy(&photo, &copy)?;
    let (login, calls) = mock_media(|_| {
        vec![
            Reply::Json(200, json!({"upload_param":"one"})),
            Reply::Upload("cdn-secret"),
            Reply::Json(
                200,
                json!({"ret":-1,"errcode":-14,"errmsg":"发送超限 cdn-secret private-context"}),
            ),
            Reply::Json(200, json!({"upload_param":"two"})),
            Reply::Upload("cdn-secret"),
            Reply::Json(200, json!({"ret":0})),
            Reply::Json(200, json!({"ret":-2})),
            Reply::Json(
                200,
                json!({"upload_full_url":"https://example.invalid/upload?secret=abc"}),
            ),
        ]
    });
    let client = Client::new(&account_id("demo-bot"), login, dir.path())?;
    let mut dedup = ImageDedup::default();
    let token = Some("private-context");
    let rejected = client.send_file_once(&photo, token, &mut dedup)?.unwrap();
    assert_eq!(rejected.status, Status::Failed);
    assert!(!rejected.error.contains("cdn-secret") && !rejected.error.contains("private-context"));
    assert_eq!(
        client
            .send_file_once(&copy, token, &mut dedup)?
            .unwrap()
            .status,
        Status::Sent
    );
    assert!(client.send_file_once(&photo, token, &mut dedup)?.is_none());
    assert_eq!(client.send_file(&photo, token)?.ret, Some(-2));
    assert!(
        !client
            .send_file(&photo, token)
            .unwrap_err()
            .to_string()
            .contains("secret")
    );
    let calls: Vec<_> = calls.into_iter().collect();
    assert_eq!(calls.len(), 8);
    assert_eq!(calls[0].body["media_type"], 1);
    let card = &calls[2].body["msg"]["item_list"][0];
    assert_eq!(card["type"], 2);
    assert_eq!(card["image_item"]["mid_size"], calls[1].bytes.len());
    Ok(())
}

#[test]
fn round_trip_filters_peers_keeps_reply_context_and_restores_verified_copies() {
    let dir = tempdir().unwrap();
    let cursor = dir.path().join("cursor.json");
    fs::write(
        &cursor,
        r#"{"bot_id":"other-bot","cursor":"not-for-this-account"}"#,
    )
    .unwrap();
    let first = inbound(12, "你好");
    let mut wrong_peer = inbound(13, "忽略");
    wrong_peer["from_user_id"] = json!("other");
    let mut no_context = inbound(14, "忽略");
    no_context["context_token"] = json!("");
    let mut quoted = inbound(18, "核对");
    quoted["item_list"][0]["ref_msg"] = json!({"svr_id":"17"});
    let (login, calls) = mock(vec![
        (
            200,
            json!({"ret":0,"get_updates_buf":"next","msgs":[first, first, wrong_peer, no_context]}),
        ),
        (200, json!({"ret":"0","message_id":16})),
        (200, json!({"ret":0,"message_id":"17"})),
        (200, json!({"msgs":[first, quoted]})),
        (200, json!({"get_updates_buf":"last","msgs":[quoted]})),
    ]);
    let account = account_id(&login.ilink_bot_id);
    let client = Client::new(&account, login.clone(), dir.path()).unwrap();
    let mut poller = client.clone();
    let batch = poller.poll().unwrap();
    assert_eq!(batch.len(), 1);
    let (msg, token) = &batch[0];
    assert_eq!(msg.body(), "你好");
    assert_eq!(msg.source_id, client.source_id());
    assert_eq!(token, "context-12");
    assert!(!serde_json::to_string(msg).unwrap().contains(token));
    assert!(!fs::read_to_string(&cursor).unwrap().contains("next"));
    poller.commit().unwrap();
    assert_eq!(client.send("答复", Some(token), None).status, Status::Sent);
    assert_eq!(
        client.send("抄送", None, Some("origin")).status,
        Status::Sent
    );
    for mut receiver in [poller, Client::new(&account, login, dir.path()).unwrap()] {
        let batch = receiver.poll().unwrap();
        assert_eq!(batch.len(), 1);
        let quote = batch[0].0.quote.as_ref().unwrap();
        assert_eq!(quote.content, "抄送");
        assert_eq!(quote.source_session_id.as_deref(), Some("origin"));
        receiver.commit().unwrap();
    }
    let calls = calls.into_iter().collect::<Vec<_>>();
    assert!(calls[0].request.starts_with("POST /ilink/bot/getupdates "));
    assert_eq!(calls[0].headers["authorizationtype"], "ilink_bot_token");
    assert_eq!(calls[0].headers["authorization"], "Bearer fake-secret");
    let uin = STANDARD.decode(&calls[0].headers["x-wechat-uin"]).unwrap();
    assert!(String::from_utf8(uin).unwrap().parse::<u32>().is_ok());
    assert_eq!(
        calls[0].body["base_info"]["channel_version"],
        concat!("agent-bridge/", env!("CARGO_PKG_VERSION"))
    );
    assert_eq!(calls[0].body["get_updates_buf"], "");
    assert_eq!(calls[3].body["get_updates_buf"], "next");
    assert_eq!(calls[4].body["get_updates_buf"], "next");
    assert!(calls[1].request.starts_with("POST /ilink/bot/sendmessage "));
    let sent = &calls[1].body["msg"];
    assert_eq!(sent["to_user_id"], "peer-a");
    assert_eq!(sent["item_list"][0]["text_item"]["text"], "答复");
    assert_eq!(sent["context_token"], "context-12");
    assert!(calls[2].body["msg"].get("context_token").is_none());
    assert_ne!(calls[2].body["msg"]["client_id"], sent["client_id"]);
    assert!(fs::read_to_string(cursor).unwrap().contains("last"));
    let history = fs::read_to_string(dir.path().join("references.json")).unwrap();
    assert!(!history.contains("context-") && !history.contains("fake-secret"));
}

#[test]
fn errors_are_redacted_and_do_not_advance_cursor_or_confirm_delivery() {
    let dir = tempdir().unwrap();
    let error = json!({"ret":"-1","errcode":-14,"errmsg":"已过期 fake-secret demo-bot peer-a context-a 机密正文","get_updates_buf":"bad","message_id":"17"});
    let (login, calls) = mock(vec![
        (200, error.clone()),
        (200, error.clone()),
        (503, error),
        (200, json!({"ret":"invalid"})),
    ]);
    let mut client = Client::new(&account_id("demo-bot"), login, dir.path()).unwrap();
    let poll_error = client.poll().unwrap_err().to_string();
    assert!(poll_error.contains("已过期") && !poll_error.contains("fake-secret"));
    client.commit().unwrap();
    let receipt = client.send("机密正文", Some("context-a"), None);
    assert_eq!(
        (receipt.status, receipt.http, receipt.ret, receipt.errcode),
        (Status::Failed, 200, Some(-1), Some(-14))
    );
    assert!(receipt.error.contains("已过期"));
    for field in ["fake-secret", "demo-bot", "peer-a", "context-a", "机密正文"] {
        assert!(!receipt.error.contains(field));
    }
    for http in [503, 200] {
        let result = client.send("下一次", None, None);
        assert_eq!((result.status, result.http), (Status::Unknown, http));
    }
    assert_eq!(calls.into_iter().count(), 4);
    assert!(!dir.path().join("cursor.json").exists());
    assert!(!dir.path().join("references.json").exists());
}

#[test]
fn typing_guard_fetches_ticket_pulses_and_cancels_on_drop() {
    let dir = tempdir().unwrap();
    let (login, calls) = ilink_mock::mock_raw(vec![
        (200, json!({"ret":0,"typing_ticket":"ticket-42"})),
        (200, json!({"ret":0})),
        (200, json!({"ret":0})),
    ]);
    let client = Client::new(&account_id("demo-bot"), login, dir.path()).unwrap();
    let guard = client.start_typing(Some("ctx-99"));

    let config_call = calls.recv_timeout(Duration::from_secs(3)).unwrap();
    assert!(config_call.request.starts_with("POST /ilink/bot/getconfig "));
    assert_eq!(config_call.body["ilink_user_id"], "peer-a");
    assert_eq!(config_call.body["context_token"], "ctx-99");

    let start_call = calls.recv_timeout(Duration::from_secs(3)).unwrap();
    assert!(start_call.request.starts_with("POST /ilink/bot/sendtyping "));
    assert_eq!(start_call.body["ilink_user_id"], "peer-a");
    assert_eq!(start_call.body["typing_ticket"], "ticket-42");
    assert_eq!(start_call.body["status"], 1);

    drop(guard);

    let cancel_call = calls.recv_timeout(Duration::from_secs(3)).unwrap();
    assert!(cancel_call.request.starts_with("POST /ilink/bot/sendtyping "));
    assert_eq!(cancel_call.body["typing_ticket"], "ticket-42");
    assert_eq!(cancel_call.body["status"], 2);
}

#[test]
fn long_poll_timeout_is_empty_but_send_timeout_is_unconfirmed() {
    let dir = tempdir().unwrap();
    for poll in [true, false] {
        let (login, calls) = mock(vec![(0, Value::Null)]);
        let mut client = Client::new(&account_id("demo-bot"), login, dir.path())
            .unwrap()
            .with_timeout(Duration::from_millis(120));
        if poll {
            assert!(client.poll().unwrap().is_empty());
        } else {
            let result = client.send("测试", None, None);
            assert_eq!(result.status, Status::Unknown);
            assert!(result.error.contains("超时"));
        }
        calls.recv_timeout(Duration::from_secs(1)).unwrap();
    }
}

#[test]
fn remote_login_and_account_are_scoped_to_the_expected_bot() {
    for url in ["", "https://edge.ilinkai.weixin.qq.com:443/"] {
        assert!(login(url).validate_remote().is_ok());
    }
    for url in [
        "http://127.0.0.1:9876",
        "https://ilinkai.weixin.qq.com:8080",
        "https://ilinkai.weixin.qq.com.invalid",
        "https://user@ilinkai.weixin.qq.com",
        "http://ilinkai.weixin.qq.com",
    ] {
        assert!(login(url).validate_remote().is_err());
    }
    let dir = tempdir().unwrap();
    assert!(Client::new("different", login(""), dir.path()).is_err());
}

#[cfg(windows)]
#[test]
fn synthetic_login_is_persisted_only_as_current_user_dpapi() {
    use bridge::ilink::{load_login, save_login};
    let dir = tempdir().unwrap();
    let value = login("");
    save_login(dir.path(), &value).unwrap();
    let bytes = fs::read(dir.path().join("login.dpapi")).unwrap();
    assert!(
        !bytes
            .windows(value.bot_token.len())
            .any(|w| w == value.bot_token.as_bytes())
    );
    let restored = load_login(dir.path()).unwrap();
    assert_eq!(restored.bot_token, value.bot_token);
    assert_eq!(restored.ilink_user_id, value.ilink_user_id);
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
}
