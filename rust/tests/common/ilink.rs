use aes::{
    Aes128,
    cipher::{BlockEncryptMut, KeyInit, block_padding::Pkcs7},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use bridge::ilink::Login;
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    sync::mpsc::{self, Receiver},
    thread,
    time::Duration,
};

pub fn login(baseurl: &str) -> Login {
    Login {
        ilink_bot_id: "demo-bot".into(),
        ilink_user_id: "peer-a".into(),
        bot_token: "fake-secret".into(),
        baseurl: baseurl.into(),
    }
}

pub struct Call {
    pub request: String,
    pub headers: BTreeMap<String, String>,
    pub body: Value,
    pub bytes: Vec<u8>,
}

pub fn mock(replies: Vec<(u16, Value)>) -> (Login, Receiver<Call>) {
    mock_media(|_| {
        replies
            .into_iter()
            .map(|(code, body)| Reply::Json(code, body))
            .collect()
    })
}

pub enum Reply {
    Json(u16, Value),
    Download(Vec<u8>),
    Upload(&'static str),
    Oversized,
}

pub fn incoming_file(id: u64, name: &str, bytes: &[u8]) -> (Value, Reply) {
    let key = [0x42u8; 16];
    let cipher = ecb::Encryptor::<Aes128>::new(&key.into());
    let mut content = bytes.to_vec();
    content.resize(bytes.len() + 16, 0);
    let encrypted = cipher
        .encrypt_padded_mut::<Pkcs7>(&mut content, bytes.len())
        .unwrap();
    let mut event = inbound(id, "");
    event["item_list"][0] = json!({"type":4, "file_item":{
        "file_name":name,"len":bytes.len().to_string(),
        "media":{"aes_key":STANDARD.encode(key),"encrypt_query_param":"a+/="}
    }});
    (event, Reply::Download(encrypted.to_vec()))
}

pub fn mock_media(replies: impl FnOnce(&str) -> Vec<Reply>) -> (Login, Receiver<Call>) {
    mock_media_inner(replies, true)
}

#[allow(dead_code)]
pub fn mock_raw(replies: Vec<(u16, Value)>) -> (Login, Receiver<Call>) {
    mock_media_inner(
        |_| {
            replies
                .into_iter()
                .map(|(code, body)| Reply::Json(code, body))
                .collect()
        },
        false,
    )
}

fn mock_media_inner(
    replies: impl FnOnce(&str) -> Vec<Reply>,
    auto_typing: bool,
) -> (Login, Receiver<Call>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let login = login(&format!("http://{}", listener.local_addr().unwrap()));
    let replies = replies(&login.baseurl);
    let (sender, receiver) = mpsc::channel();
    thread::spawn(move || {
        for reply in replies {
            let mut pending = Some(reply);
            while let Some(current) = pending.take() {
                let (mut stream, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(&stream);
                let mut request = String::new();
                reader.read_line(&mut request).unwrap();
                let mut headers = BTreeMap::new();
                for line in reader.by_ref().lines() {
                    let line = line.unwrap();
                    if line.is_empty() {
                        break;
                    }
                    let (key, val) = line.split_once(':').unwrap();
                    headers.insert(key.to_ascii_lowercase(), val.trim().to_owned());
                }
                let len = headers
                    .get("content-length")
                    .map_or(0, |s| s.parse().unwrap());
                let mut bytes = vec![0; len];
                reader.read_exact(&mut bytes).unwrap();
                let body = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
                if auto_typing
                    && (request.contains("/getconfig") || request.contains("/sendtyping"))
                {
                    let ack = b"{\"ret\":0}";
                    let _ = write!(
                        stream,
                        "HTTP/1.1 200 Mock\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
                        ack.len()
                    );
                    let _ = stream.write_all(ack);
                    pending = Some(current);
                    continue;
                }
                let _ = sender.send(Call {
                    request,
                    headers,
                    body,
                    bytes,
                });
                let (status, headers, bytes) = match current {
                    Reply::Json(status, body) => (
                        status,
                        "Content-Type: application/json".into(),
                        body.to_string().into_bytes(),
                    ),
                    Reply::Download(data) => {
                        (200, "Content-Type: application/octet-stream".into(), data)
                    }
                    Reply::Upload(reference) => {
                        (200, format!("X-Encrypted-Param: {reference}"), vec![])
                    }
                    Reply::Oversized => {
                        write!(
                            stream,
                            "HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 524288017\r\n\r\n"
                        )
                        .unwrap();
                        continue;
                    }
                };
                if status == 0 {
                    thread::sleep(Duration::from_millis(500));
                    continue;
                }
                write!(stream, "HTTP/1.1 {status} Mock\r\nConnection: close\r\n{headers}\r\nContent-Length: {}\r\n\r\n", bytes.len()).unwrap();
                stream.write_all(&bytes).unwrap();
            }
        }
    });
    (login, receiver)
}

pub fn inbound(id: u64, text: &str) -> Value {
    json!({"from_user_id":"peer-a","message_id":id,"message_type":1,
        "context_token":format!("context-{id}"),"item_list":[{"type":1,"text_item":{"text":text}}]})
}
