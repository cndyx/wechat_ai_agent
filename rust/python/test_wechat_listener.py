"""Synthetic SDK only. Also used by the Rust subprocess test."""

import io
import json
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import wechat_listener


@contextmanager
def mock_sdk(messages, downloads=None):
    callbacks = {}
    listener = Mock()
    listener.add_listener.side_effect = callbacks.__setitem__

    def start():
        print("mock SDK diagnostic")
        for message in messages:
            user = message["username"]
            if user in callbacks:
                callbacks[user](message, listener)

    listener.start.side_effect = start

    def download(_user, local_id, *, save_dir, shard, tier=None):
        name = (downloads or {}).get(local_id)
        if callable(name):
            name = name()
        if name:
            path = Path(save_dir) / name
            path.write_bytes(b"fixture")
            return str(path)

    downloader = Mock()
    downloader.download_image.side_effect = download
    downloader.download_file.side_effect = download
    sdk = SimpleNamespace(
        WeChatDB=Mock(side_effect=lambda account, workdir: SimpleNamespace(
            account=account, account_dir=workdir, get_self_info=lambda: {"username": "wxid_self"})),
        Listener=Mock(return_value=listener),
        MediaDownloader=Mock(return_value=downloader),
    )
    with patch.dict(sys.modules, {"wechatauto": sdk, "wechatauto.db": sdk}):
        yield sdk


class ListenerTests(unittest.TestCase):
    def run_worker(self, config, *commands):
        stdin = io.StringIO("".join(json.dumps(row) + "\n" for row in (config, *commands)))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.multiple(sys, stdin=stdin, stdout=stdout, stderr=stderr):
            status = wechat_listener.main()
        return status, [json.loads(s) for s in stdout.getvalue().splitlines()], stderr.getvalue()

    def test_only_selected_messages_and_metadata_are_emitted(self):
        base = dict(username="team@chatroom", sender_username="wxid_a", local_id=7,
                    sort_seq=88, shard="message_1", create_time=111, type="文本",
                    content="wxid_a:\n/ai 核对\n第二行")
        messages = [
            dict(base, sender_username="wxid_self"),
            dict(base, username="other"),
            dict(base, type="系统消息"),
            dict(base, ignored="private"),
            dict(base, type="图片", content="<msg><img data='private'/></msg>"),
            dict(base, type="文件/链接/卡片", content=(
                "wxid_a:\n<msg><appmsg><type>74</type><title>清单&amp;图纸.zip</title>"
                "<appattach>private</appattach></appmsg></msg>")),
        ]
        with TemporaryDirectory() as directory, mock_sdk(messages) as sdk:
            config = dict(account="wxid_self_dir", state_dir=directory,
                          sources=["team@chatroom", "team@chatroom"])
            status, events, diagnostics = self.run_worker(config)
            self.assertEqual(status, 0)
            self.assertIn("mock SDK diagnostic", diagnostics)
            self.assertEqual(len(events), 3)
            self.assertEqual(events[0], {"event": "wechat", "raw": base})
            self.assertEqual(events[1]["raw"]["content"], "")
            self.assertIn("<type>74</type><title>清单&amp;图纸.zip</title>", events[2]["raw"]["content"])
            self.assertNotIn("private", json.dumps(events) + diagnostics)
            sdk.WeChatDB.assert_called_once_with(account=config["account"],
                                                workdir=str(Path(directory) / "database-cache"))
            self.assertEqual(sdk.Listener.call_args.kwargs["watermark_file"],
                             str(Path(directory) / "listener-watermark.json"))
            listener = sdk.Listener.return_value
            listener.add_listener.assert_called_once()
            listener.save_watermark.assert_called_once_with(force=True)
            listener.start.assert_called_once()
            listener.stop.assert_called_once()

    def test_local_images_and_file_are_looked_up_by_message_and_shard(self):
        base = dict(username="wxid_a", sender_username="wxid_a", sort_seq=88, shard="message_2",
                    create_time=111, type="图片", content="<msg><img data='private'/></msg>")
        messages = [dict(base, local_id=n) for n in range(1, 4)]
        messages.append(dict(base, local_id=4, type="文件/链接/卡片",
                             content="<msg><appmsg><type>6</type><title>样本.pdf</title></appmsg></msg>"))
        downloads = {1: "1_h.png", 2: "2.png", 3: "3_thumb.jpg", 4: "4.pdf"}
        with TemporaryDirectory() as directory, mock_sdk(messages, downloads) as sdk:
            status, events, _ = self.run_worker(dict(
                account="demo", state_dir=directory, sources=["wxid_a"]))
            self.assertEqual(status, 0)
            media = [row["media"]["0"] for row in events]
            self.assertEqual([m["quality"] for m in media[:3]], ["原图", "普通图", "缩略图"])
            self.assertEqual(media[3]["type"], "file")
            for n, item in enumerate(media, 1):
                path = Path(item["path"])
                self.assertTrue(path.is_file() and path.is_relative_to(Path(directory) / "media"))
                self.assertEqual(path.name, downloads[n])
            downloader = sdk.MediaDownloader.return_value
            self.assertEqual(downloader.download_image.call_count, 3)
            for n, call in enumerate(downloader.download_image.call_args_list, 1):
                self.assertEqual(call.args, ("wxid_a", n))
                self.assertEqual(call.kwargs["tier"], "best")
                self.assertEqual(call.kwargs["shard"], "message_2")
            downloader.download_file.assert_called_once_with(
                "wxid_a", 4, shard="message_2", save_dir=str(Path(media[3]["path"]).parent))

    def test_missing_media_keeps_message_without_exporting_external_paths_or_error_details(self):
        base = dict(username="wxid_a", sender_username="wxid_a", sort_seq=88,
                    local_id=1, type="图片", content="")
        with TemporaryDirectory() as directory, mock_sdk([base, dict(base, local_id=2)]) as sdk:
            sdk.MediaDownloader.return_value.download_image.side_effect = [
                RuntimeError("private"), __file__]
            status, events, diagnostics = self.run_worker(dict(
                account="demo", state_dir=directory, sources=["wxid_a"]))
            self.assertEqual(status, 0)
            self.assertEqual(len(events), 2)
            self.assertTrue(all("media" not in e for e in events))
            self.assertNotIn("private", diagnostics)
            self.assertIn("RuntimeError", diagnostics)

    def test_forward_records_keep_text_not_transfer_attributes(self):
        message = dict(username="wxid_a", sender_username="wxid_a", type="文件/链接/卡片",
                       content="""<msg><appmsg><type>19</type><title>合并的聊天</title><des>private</des>
                       <recorditem><![CDATA[<recordinfo><datalist><dataitem datatype="1" dataid="private">
                       <sourcename>小张</sourcename><datadesc>真实正文</datadesc></dataitem>
                       <dataitem datatype="8"><datatitle>文件名.pdf</datatitle><cdn>private</cdn></dataitem>
                       </datalist></recordinfo>]]></recorditem></appmsg></msg>""")
        with TemporaryDirectory() as directory, mock_sdk([message]) as sdk:
            status, events, _ = self.run_worker(dict(
                account="demo", state_dir=directory, sources=["wxid_a"]))
            self.assertEqual(status, 0)
            content = events[0]["raw"]["content"]
            self.assertIn("真实正文", content)
            self.assertIn("文件名.pdf", content)
            self.assertNotIn("private", content)
            sdk.MediaDownloader.return_value.download_file.assert_not_called()

    def test_74_refresh_uses_a_read_only_snapshot_for_old_downloaders(self):
        msg = dict(username="wxid_a", sender_username="wxid_a", type="文件/链接/卡片",
                   local_id=9, sort_seq=90, shard="message_2",
                   content="<msg><appmsg><type>74</type><title>外部名称.pdf</title>"
                           "<md5>1234567890abcdef1234567890abcdef</md5></appmsg></msg>")
        key = wechat_listener.media_id("demo", msg)
        files = iter([None, None, "cached.pdf"])
        with TemporaryDirectory() as directory, mock_sdk([msg], {9: lambda: next(files)}) as sdk:
            status, events, _ = self.run_worker(dict(
                account="demo", state_dir=directory, sources=["wxid_a"]), {"refresh": [key]})
            self.assertEqual(status, 0)
            self.assertNotIn("md5", str(events))
            self.assertNotIn("media", events[0])
            item = events[1]["updates"][key]
            self.assertEqual(item["display_name"], "外部名称.pdf")
            self.assertTrue(item["path"].endswith("cached.pdf"))
            snapshot = sdk.MediaDownloader.call_args.args[0].get_message_row()
            self.assertEqual(snapshot["shard"], "message_2")
            self.assertIn("<type>6</type>", snapshot["content"])
            self.assertIn("<type>74</type>", msg["content"])

    def test_sdk_failure_has_no_event_or_message_payload(self):
        with TemporaryDirectory() as directory, mock_sdk([]) as sdk:
            sdk.WeChatDB.side_effect = RuntimeError("private")
            status, events, diagnostics = self.run_worker(dict(
                account="demo", state_dir=directory, sources=["wxid_a"]))
            self.assertEqual((status, events), (1, []))
            self.assertIn("RuntimeError", diagnostics)
            self.assertNotIn("private", diagnostics)


if __name__ == "__main__":
    unittest.main()
