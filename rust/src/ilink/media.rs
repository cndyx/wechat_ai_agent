//! iLink CDN wire format: AES-128-ECB with a single PKCS#7 trailer.
//! Only the bot API receives the login and context token.
use super::Client;
use crate::{
    delivery::{ImageDedup, Kind, Receipt, Status, file_kind},
    message::{Message, MessageItem},
};
use aes::{
    Aes128,
    cipher::{
        BlockDecryptMut, BlockEncryptMut, KeyInit,
        block_padding::{NoPadding, Pkcs7},
    },
};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use imagesize::ImageType;
use md5::Md5;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{BufRead, BufReader, Read, Seek, Write},
    path::Path,
    time::Duration,
};
use tempfile::NamedTempFile;
use ureq::http::Uri;

const CDN: &str = "https://novac2c.cdn.weixin.qq.com";
const LIMIT: u64 = 500 * 1024 * 1024;
const TOO_LARGE: &str = "超过 500 MiB 上限";
const BLOCK: usize = 16;

// Read whole blocks even when a TCP read ends mid-block. The final chunk
// alone is padded/unpadded, including a full block at the size limit.
fn chunks(
    input: impl Read,
    mut process: impl FnMut(&mut Vec<u8>, bool) -> Result<()>,
) -> Result<()> {
    const CHUNK: usize = 256 * 1024;
    let mut source = BufReader::new(input);
    let mut buf = Vec::with_capacity(CHUNK + BLOCK);
    while !source.fill_buf()?.is_empty() {
        buf.clear();
        source.by_ref().take(CHUNK as u64).read_to_end(&mut buf)?;
        process(&mut buf, source.fill_buf()?.is_empty())?;
    }
    Ok(())
}

fn media_key(item: &Value) -> Result<[u8; BLOCK]> {
    let mut bytes = if let Some(key) = item["aeskey"].as_str().filter(|s| !s.is_empty()) {
        hex::decode(key)?
    } else {
        STANDARD.decode(item["media"]["aes_key"].as_str().unwrap_or_default())?
    };
    if bytes.len() == 32 {
        bytes = hex::decode(bytes)?;
    }
    bytes
        .try_into()
        .map_err(|_| anyhow::anyhow!("附件格式错误"))
}

fn decrypt(input: impl Read, output: &mut impl Write, key: &[u8; BLOCK], limit: u64) -> Result<()> {
    let cipher = ecb::Decryptor::<Aes128>::new(key.into());
    let mut size = 0;
    chunks(input, |buf, last| {
        ensure!(size + buf.len() as u64 <= limit + BLOCK as u64, TOO_LARGE);
        let plain = if last {
            cipher.clone().decrypt_padded_mut::<Pkcs7>(buf)
        } else {
            cipher.clone().decrypt_padded_mut::<NoPadding>(buf)
        }
        .map_err(|_| anyhow::anyhow!("附件数据不完整"))?;
        size += plain.len() as u64;
        ensure!(size <= limit, TOO_LARGE);
        output.write_all(plain)?;
        Ok(())
    })?;
    ensure!(size > 0, "附件为空");
    Ok(())
}

#[test]
fn download_limit_counts_plaintext_and_allows_exactly_one_padding_block() {
    let key = [0x11; BLOCK];
    let limit = 256 * 1024;
    for size in [limit - 1, limit, limit + 1, limit + BLOCK] {
        let mut input = vec![42; size + BLOCK];
        let bytes = ecb::Encryptor::<Aes128>::new(&key.into())
            .encrypt_padded_mut::<Pkcs7>(&mut input, size)
            .unwrap();
        let mut result = Vec::new();
        let status = decrypt(bytes, &mut result, &key, limit as u64);
        if size <= limit {
            status.unwrap();
            assert_eq!(result, vec![42; size]);
        } else {
            assert_eq!(status.unwrap_err().to_string(), TOO_LARGE);
        }
    }
}

fn filename(name: &str, fallback: &str) -> String {
    let leaf = name.rsplit(['/', '\\']).next().unwrap_or_default();
    let clean = leaf
        .trim_end_matches(['.', ' '])
        .replace(|c: char| c.is_control() || r#"<>:"|?*"#.contains(c), "_");
    let stem = clean
        .split('.')
        .next()
        .unwrap_or_default()
        .trim()
        .to_ascii_uppercase();
    if stem.is_empty()
        || matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        || ((stem.starts_with("COM") || stem.starts_with("LPT"))
            && stem.len() == 4
            && stem.as_bytes()[3].is_ascii_digit())
    {
        fallback.into()
    } else {
        clean
    }
}

fn image_extension(file: &mut File) -> Result<&'static str> {
    file.rewind()?;
    let mut reader = BufReader::new(file);
    let kind = imagesize::reader_type(&mut reader)?;
    let ext = match kind {
        ImageType::Jpeg => "jpg",
        ImageType::Png => "png",
        ImageType::Gif => "gif",
        ImageType::Webp => "webp",
        ImageType::Bmp => "bmp",
        ImageType::Tiff => "tiff",
        _ => bail!("无法识别图片"),
    };
    reader.rewind()?;
    let dimensions = kind.reader_size(&mut reader)?;
    ensure!(
        dimensions.width > 0 && dimensions.height > 0,
        "图片尺寸无效"
    );
    Ok(ext)
}

impl Client {
    pub fn send_file(&self, path: &Path, context_token: Option<&str>) -> Result<Receipt> {
        self.send_file_once(path, context_token, &mut ImageDedup::default())?
            .context("附件已发送")
    }

    /// None means these exact image bytes were already delivered to this recipient.
    pub fn send_file_once(
        &self,
        path: &Path,
        context_token: Option<&str>,
        dedup: &mut ImageDedup,
    ) -> Result<Option<Receipt>> {
        let token = context_token
            .filter(|s| !s.is_empty())
            .context("发送附件需要会话上下文")?;
        let name = path
            .file_name()
            .and_then(|s| s.to_str())
            .context("附件名无效")?;
        let image = file_kind(name) == Kind::Image;
        let file = File::open(path).context("附件读取失败")?;
        let metadata = file.metadata()?;
        ensure!(metadata.is_file() && metadata.len() > 0, "需要非空文件");
        ensure!(metadata.len() <= LIMIT, TOO_LARGE);
        let mut key = [0u8; BLOCK];
        let mut filekey = [0u8; BLOCK];
        for bytes in [&mut key, &mut filekey] {
            getrandom::fill(bytes).map_err(|_| anyhow::anyhow!("无法生成附件参数"))?;
        }
        let filekey = hex::encode(filekey);
        let cipher = ecb::Encryptor::<Aes128>::new(&key.into());
        let mut encrypted = tempfile::tempfile_in(&self.dir)?;
        let mut md5 = Md5::new();
        let mut digest = Sha256::new();
        let mut size = 0;
        // Stage once: iLink requires the plaintext MD5 and encrypted size before upload.
        chunks(file, |buf, last| {
            let len = buf.len();
            size += len as u64;
            ensure!(size <= LIMIT, TOO_LARGE);
            md5.update(&buf[..]);
            if image {
                digest.update(&buf[..]);
            }
            let data = if last {
                buf.resize(len + BLOCK, 0);
                cipher.clone().encrypt_padded_mut::<Pkcs7>(buf, len)
            } else {
                cipher.clone().encrypt_padded_mut::<NoPadding>(buf, len)
            }
            .map_err(|_| anyhow::anyhow!("附件准备失败"))?;
            encrypted.write_all(data)?;
            Ok(())
        })?;
        ensure!(size == metadata.len(), "读取时文件大小已改变");
        let digest = if image {
            let Some(hash) = dedup.pending_digest(self.source_id(), digest.finalize().into())
            else {
                return Ok(None);
            };
            Some(hash)
        } else {
            None
        };
        let cipher_size = encrypted.stream_position()?;
        encrypted.rewind()?;
        let request = json!({
            "filekey": filekey,
            "media_type": if image { 1 } else { 3 },
            "to_user_id": self.login.ilink_user_id,
            "rawsize": size,
            "rawfilemd5": hex::encode(md5.finalize()),
            "filesize": cipher_size,
            "no_need_thumb": true,
            "aeskey": hex::encode(key),
        });
        let (receipt, target) = self
            .post("getuploadurl", request, 20)
            .map_err(|_| anyhow::anyhow!("申请附件上传地址失败"))?;
        if receipt.status != Status::Sent {
            return Ok(Some(receipt));
        }
        let reference = self.upload(&target, &filekey, encrypted)?;
        let media = json!({
            "encrypt_query_param": reference,
            "aes_key": STANDARD.encode(hex::encode(key)),
            "encrypt_type": 1,
        });
        let item = if image {
            json!({"type":2, "image_item":{"media":media, "mid_size":cipher_size}})
        } else {
            json!({"type":4, "file_item":{"file_name":name, "len":size.to_string(),"media":media}})
        };
        let (receipt, _) = self.send_item(item, Some(token));
        if let Some(hash) = digest {
            dedup.record(self.source_id(), hash, receipt.status);
        }
        Ok(Some(receipt))
    }

    fn upload(&self, target: &Value, filekey: &str, encrypted: File) -> Result<String> {
        let request =
            if let Some(full) = target["upload_full_url"].as_str().filter(|s| !s.is_empty()) {
                let url: Uri = full.parse().map_err(|_| anyhow::anyhow!("上传地址无效"))?;
                let allowed = if self.cdn() == CDN {
                    url.scheme_str() == Some("https")
                        && url
                            .host()
                            .is_some_and(|host| host.ends_with(".weixin.qq.com"))
                } else {
                    full.starts_with(&format!("{}/", self.cdn()))
                };
                ensure!(allowed, "上传地址不属于当前服务");
                self.agent.post(url)
            } else {
                let param = target["upload_param"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .context("缺少附件上传地址")?;
                self.agent
                    .post(format!("{}/c2c/upload", self.cdn()))
                    .query("encrypted_query_param", param)
                    .query("filekey", filekey)
            };
        let response = request
            .header("Content-Type", "application/octet-stream")
            .config()
            .timeout_global(Some(self.timeout.unwrap_or(Duration::from_secs(900))))
            .build()
            .send(encrypted)
            .map_err(|_| anyhow::anyhow!("附件上传失败"))?;
        ensure!(
            response.status().is_success(),
            "附件上传失败 · HTTP {}",
            response.status().as_u16()
        );
        response
            .headers()
            .get("x-encrypted-param")
            .and_then(|h| h.to_str().ok())
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .context("附件上传未返回下载引用")
    }

    fn cdn(&self) -> &str {
        let base = self.login.base();
        if base.starts_with("http://") {
            base
        } else {
            CDN
        }
    }

    pub(super) fn download_items(&self, raw: &Value, message: &mut Message) {
        for (index, item) in message.items.iter_mut().enumerate() {
            let wire = &raw["item_list"][index];
            let (kind, data) = match wire["type"].as_u64() {
                Some(2) => ("图片", &wire["image_item"]),
                Some(4) => ("文件", &wire["file_item"]),
                Some(5) if wire["video_item"].is_object() => ("视频", &wire["video_item"]),
                _ => continue,
            };
            *item = self
                .download(kind, data, &message.id, index)
                .unwrap_or_else(|error| {
                    // Never expose the download URL, keys or local filesystem errors.
                    let reason = match error.to_string().as_str() {
                        TOO_LARGE => TOO_LARGE,
                        "下载失败" => "下载失败",
                        "下载超时" => "下载超时",
                        _ => "下载或解密失败",
                    };
                    MessageItem::Unavailable {
                        kind: kind.into(),
                        reason: reason.into(),
                    }
                });
        }
    }

    fn download(&self, kind: &str, value: &Value, id: &str, index: usize) -> Result<MessageItem> {
        let key = media_key(value)?;
        let param = value["media"]["encrypt_query_param"]
            .as_str()
            .filter(|s| !s.is_empty())
            .context("缺少媒体引用")?;
        let mut response = self
            .agent
            .get(format!("{}/c2c/download", self.cdn()))
            .query("encrypted_query_param", param)
            .config()
            .timeout_recv_response(Some(self.timeout.unwrap_or(Duration::from_secs(40))))
            .timeout_global(Some(self.timeout.unwrap_or(Duration::from_secs(900))))
            .build()
            .call()
            .map_err(|e| {
                if matches!(e, ureq::Error::Timeout(_)) {
                    anyhow::anyhow!("下载超时")
                } else {
                    anyhow::anyhow!("下载失败")
                }
            })?;
        ensure!(response.status().is_success(), "下载失败");
        if let Some(size) = response.headers().get("content-length") {
            ensure!(
                size.to_str()?.parse::<u64>()? <= LIMIT + BLOCK as u64,
                TOO_LARGE
            );
        }
        let event = format!(
            "ilink:{}:{}:{id}",
            self.login.ilink_bot_id, self.login.ilink_user_id
        );
        let dir = self
            .dir
            .join("media")
            .join(hex::encode(Sha256::digest(event)))
            .join(index.to_string());
        fs::create_dir_all(&dir)?;
        let mut staged = NamedTempFile::new_in(&dir)?;
        decrypt(
            response.body_mut().as_reader(),
            staged.as_file_mut(),
            &key,
            LIMIT,
        )?;
        let display_name = if kind == "图片" {
            format!("image.{}", image_extension(staged.as_file_mut())?)
        } else {
            filename(
                value["file_name"].as_str().unwrap_or_default(),
                if kind == "视频" {
                    "video.mp4"
                } else {
                    "file.bin"
                },
            )
        };
        let path = dir.join(&display_name);
        staged.persist(&path)?;
        let path = path.to_string_lossy().into_owned();
        Ok(if kind == "图片" {
            MessageItem::Image {
                path,
                quality: String::new(),
            }
        } else {
            MessageItem::File { path, display_name }
        })
    }
}

#[test]
#[ignore = "manual release test, needs about 1 GiB of temporary disk space"]
fn offline_500_mib_boundary() -> Result<()> {
    use std::{io, time::Instant};

    assert_eq!(LIMIT, 500 * 1024 * 1024);
    let start = Instant::now();
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("target");
    let mut wire = tempfile::tempfile_in(&dir)?;
    let mut restored = tempfile::tempfile_in(&dir)?;
    let key = [0x42u8; BLOCK];
    let cipher = ecb::Encryptor::<Aes128>::new(&key.into());
    let mut expected = Sha256::new();
    let mut buf = vec![0u8; 256 * 1024];
    for n in 0..LIMIT / buf.len() as u64 {
        buf.fill(n as u8);
        expected.update(&buf);
        let size = buf.len();
        wire.write_all(
            cipher
                .clone()
                .encrypt_padded_mut::<NoPadding>(&mut buf, size)
                .unwrap(),
        )?;
    }
    assert_eq!(wire.stream_position()?, LIMIT);
    let mut trailer = [0u8; BLOCK];
    wire.write_all(
        cipher
            .clone()
            .encrypt_padded_mut::<Pkcs7>(&mut trailer, 0)
            .unwrap(),
    )?;
    assert_eq!(wire.metadata()?.len(), LIMIT + BLOCK as u64);
    let generated = start.elapsed();

    wire.rewind()?;
    decrypt(&mut wire, &mut restored, &key, LIMIT)?;
    assert_eq!(restored.metadata()?.len(), LIMIT);
    restored.rewind()?;
    let mut actual = Sha256::new();
    assert_eq!(io::copy(&mut restored, &mut actual)?, LIMIT);
    assert_eq!(actual.finalize(), expected.finalize());
    let verified = start.elapsed();

    // Both payloads have the same encrypted length. Only the final block changes.
    wire.seek(io::SeekFrom::Start(LIMIT))?;
    wire.write_all(cipher.encrypt_padded_mut::<Pkcs7>(&mut trailer, 1).unwrap())?;
    assert_eq!(wire.metadata()?.len(), LIMIT + BLOCK as u64);
    wire.rewind()?;
    let error = decrypt(&mut wire, &mut io::sink(), &key, LIMIT).unwrap_err();
    assert_eq!(error.to_string(), TOO_LARGE);
    let total = start.elapsed();
    eprintln!(
        "generated {generated:.3?}, restored {LIMIT} B and verified SHA-256 in {:.3?}, rejected {} B in {:.3?}, total {total:.3?}",
        verified - generated,
        LIMIT + 1,
        total - verified
    );
    Ok(())
}
