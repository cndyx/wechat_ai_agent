"""Read one UTF-8 config, stream WeChat events and recheck requested local media."""

import hashlib
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from xml.etree import ElementTree as ET


def parse_xml(content):
    if not content or "<!DOCTYPE" in content:
        return None
    try:
        return ET.fromstring(content)
    except ET.ParseError:
        return None


def copy_fields(source, target, fields):
    for tag in fields:
        if value := source.findtext(tag):
            ET.SubElement(target, tag).text = value


def record_metadata(record):
    """Keep forwarded lines in display order, excluding transfer metadata."""
    if record is None:
        return ""
    source = record.find("recordinfo")
    if source is None:
        source = parse_xml(record.text)
    if source is None:
        return ""
    root = ET.Element("recordinfo")
    lines = ET.SubElement(root, "datalist")
    for item in source.iter("dataitem"):
        kind = item.get("datatype", "")
        row = ET.SubElement(lines, "dataitem", datatype=kind)
        copy_fields(item, row, ("sourcename", "sourcetime", "datatitle"))
        if kind == "1":
            copy_fields(item, row, ("datadesc",))
        if sender := item.findtext("dataitemsource/realchatname"):
            ET.SubElement(ET.SubElement(row, "dataitemsource"), "realchatname").text = sender
    return ET.tostring(root, encoding="unicode")


def card_metadata(content):
    """Keep the SDK's appmsg shape without passing on transfer information."""
    message = parse_xml(content)
    app = message.find("appmsg") if message is not None else None
    if app is None:
        return "", ""
    root = ET.Element("msg")
    card = ET.SubElement(root, "appmsg")
    subtype = app.findtext("type")
    copy_fields(app, card, ("type", "title"))
    if subtype == "5":
        copy_fields(app, card, ("des", "content", "url"))
    elif subtype == "19":
        ET.SubElement(card, "recorditem").text = record_metadata(app.find("recorditem"))
    return ET.tostring(root, encoding="unicode"), subtype


def media_id(account, message):
    # Match channels::wechat's event ID. Local message numbers can repeat across shards.
    identity = [account, message["username"], message.get("shard") or "",
                str(message["local_id"]), str(message["sort_seq"])]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def file74(db, user, local_id, content, options):
    """Old SDKs accept only type 6. Give their file verifier a read-only card view."""
    from wechatauto import MediaDownloader

    root = parse_xml(content)
    app = root.find("appmsg") if root is not None else None
    if app is None or app.findtext("type") != "74" or not app.findtext("md5"):
        return None
    app.find("type").text = "6"
    row = dict(content=ET.tostring(root, encoding="unicode"),
               local_type=(6 << 32) | 49, shard=options["shard"])
    card = SimpleNamespace(account_dir=db.account_dir, get_message_rows_for_media=lambda *_: [row],
                           get_message_row=lambda *_, **__: row)
    return MediaDownloader(card, save_dir=options["save_dir"]).download_file(user, local_id, **options)


def local_media(downloader, directory, message, recheck_db=None):
    user, local_id = message["username"], message["local_id"]
    directory.mkdir(parents=True, exist_ok=True)
    image = message["type"] == "图片"
    options = dict(save_dir=str(directory), shard=message.get("shard"))
    if image:
        result = downloader.download_image(user, local_id, tier="best", **options)
    else:
        result = downloader.download_file(user, local_id, **options)
        if not result and recheck_db is not None:
            result = file74(recheck_db, user, local_id, message["content"], options)
    if not result:
        return None
    path = Path(result).resolve()
    if not path.is_relative_to(directory.resolve()) or not path.is_file():
        return None
    if image:
        quality = "普通图"
        if path.stem.endswith("_h"):
            quality = "原图"
        elif path.stem.endswith("_thumb"):
            quality = "缩略图"
        return dict(type="image", path=str(path), quality=quality)
    return dict(type="file", path=str(path), display_name=message.get("title") or path.name)


def listen(config, output):
    from wechatauto import MediaDownloader
    from wechatauto.db import Listener, WeChatDB

    account = config["account"]
    sources = config["sources"]
    if not account or not isinstance(sources, list) or not sources:
        raise ValueError("缺少个人微信账号或监听来源")
    state = Path(config["state_dir"])
    workdir = state / "database-cache"
    workdir.mkdir(parents=True, exist_ok=True)
    db = WeChatDB(account=account, workdir=str(workdir))
    if db.account != account:
        raise RuntimeError("微信账号不匹配")
    self_id = db.get_self_info()["username"]
    media_dir = state / "media"
    downloader = MediaDownloader(db, save_dir=str(media_dir), image_key_scan_timeout=0)
    lock = Lock()
    pending = {}
    quality = {"缩略图": 1, "普通图": 2, "原图": 3}

    def send(event):
        line = json.dumps(event, ensure_ascii=False)
        # The SDK dispatches conversations while a refresh can also complete.
        with lock:
            output.write(line + "\n")
            output.flush()

    def read_media(key, row, recheck_db=None):
        try:
            return local_media(downloader, media_dir / key, row, recheck_db)
        except Exception as exc:
            print(f"个人微信附件未就绪 · {type(exc).__name__}", file=sys.stderr)
            return None

    def emit(message, _listener):
        sender = message.get("sender_username")
        if not sender or sender == self_id or message.get("is_self"):
            return
        kind = message["type"]
        subtype = ""
        if kind == "文本":
            content = message["content"]
        elif kind == "图片":
            content = ""
        elif kind in ("文件", "文件/链接/卡片"):
            card = message["content"].removeprefix(f"{sender}:\n")
            content, subtype = card_metadata(card)
        else:
            return
        raw = {key: message[key] for key in (
            "username", "sender_username", "type", "local_id", "sort_seq", "create_time", "shard"
        ) if key in message}
        raw["content"] = content
        event = {"event": "wechat", "raw": raw}
        if kind in ("图片", "文件") or subtype in ("6", "74"):
            key = media_id(account, raw)
            media = read_media(key, raw)
            if media:
                event["media"] = {0: media}
            if kind == "图片" and (not media or media["quality"] != "原图"):
                pending[key] = (raw, quality[media["quality"]] if media else 0)
            elif subtype == "74" and not media:
                title = parse_xml(content).findtext("appmsg/title")
                pending[key] = (dict(raw, content=card, title=title), 0)
        send(event)

    listener = Listener(db, interval=0.5, persist_interval=0, max_retries=0,
                        watermark_file=str(state / "listener-watermark.json"))
    for source in dict.fromkeys(sources):
        listener.add_listener(source, emit)
    listener.save_watermark(force=True)
    listener.start()
    try:
        print("个人微信只读监听已就绪", file=sys.stderr, flush=True)
        for line in sys.stdin:
            updates = {}
            for key in json.loads(line)["refresh"]:
                if previous := pending.pop(key, None):
                    row, before = previous
                    media = read_media(key, row, db)
                    if media and (media["type"] == "file" or quality[media["quality"]] > before):
                        updates[key] = media
            send({"event": "refreshed", "updates": updates})
    finally:
        listener.stop()


def main():
    output = sys.stdout
    # The upstream package can print during import or while listening.
    with redirect_stdout(sys.stderr):
        try:
            listen(json.loads(sys.stdin.readline()), output)
        except Exception as exc:
            print(f"个人微信监听失败 · {type(exc).__name__}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
