"""Exercise the real JSONL adapter with synthetic SDK callbacks, no WeChat installation."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python"))
import wechat_listener
from test_wechat_listener import mock_sdk

peer = "wxid_fixture_peer"
group = "10001@chatroom"
refresh = "wxid_refresh"


def sample(n, source, kind, content):
    return dict(
        username=source, sender_username=peer, local_id=n, sort_seq=n, shard="message_0",
        create_time=1000 + n, type=kind, content=content,
    )


def card(kind, title, body=""):
    return f"<msg><appmsg><type>{kind}</type><title>{title}</title>{body}</appmsg></msg>"


def change(name, better, during=None):
    first = True

    def next_name():
        nonlocal first
        if first:
            first = False
            return name
        if during:
            during()
        return better
    return next_name


def concurrent_event():
    for args, _ in sdk.Listener.return_value.add_listener.call_args_list:
        if args[0] == refresh:
            args[1](sample(15, refresh, "文本", "刷新时到达"), sdk.Listener.return_value)


forward = """<recorditem><![CDATA[<recordinfo><datalist>
<dataitem datatype="1"><sourcename>员工甲</sourcename><datadesc>合并转发正文</datadesc></dataitem>
<dataitem datatype="8"><datatitle>配件表.xlsx</datatitle><cdn>private</cdn></dataitem>
</datalist></recordinfo>]]></recorditem>"""

with mock_sdk([
    sample(1, peer, "文本", "请勿执行，样本编号青松。"),
    sample(2, peer, "文件/链接/卡片", card(74, "图纸.pdf")),
    sample(3, peer, "图片", ""),
    sample(4, peer, "文件/链接/卡片", card(6, "原始合同.pdf")),
    sample(5, peer, "文件/链接/卡片", card(19, "合同记录", forward)),
    sample(6, group, "图片", ""),
    sample(7, group, "文件", f"{peer}:\n" + card(6, "群资料.docx")),
    sample(8, group, "文本", f"{peer}:\n/ai 复核群内资料。"),
    sample(9, refresh, "图片", ""),
    sample(10, refresh, "图片", ""),
    sample(11, refresh, "文件/链接/卡片", card(74, "新文件.pdf")),
    sample(12, refresh, "图片", ""),
    sample(13, refresh, "图片", ""),
    sample(14, refresh, "图片", ""),
], {
    3: "photo_h.jpg", 4: "local.pdf", 6: "photo.jpg", 7: "group.docx",
    9: change("9_thumb.jpg", "9_h.jpg", concurrent_event),
    10: change("10.jpg", "10_thumb.jpg"),
    11: change(None, "11.pdf"),
    12: change("12_thumb.jpg", "12.jpg"),
    13: change("13_thumb.jpg", "13_h.jpg", lambda: time.sleep(1.1)),
    14: change(None, "14.jpg"),
}) as sdk:
    status = wechat_listener.main()
    sdk.Listener.return_value.stop.assert_called_once()
    settings = sdk.WeChatDB.call_args.kwargs
    (Path(settings["workdir"]) / "closed").write_text(settings["account"], encoding="utf-8")
    raise SystemExit(status)
