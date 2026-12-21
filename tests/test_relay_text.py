from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge.relay.text import channel_text
from agent_bridge.relay.settings import Source


MARKER = ':codex-file-citation{path="Z:/资料/泵轴BOM.xlsx" artifact_kind="workbook" purpose="source" sheet="总BOM" range="D30:G31"}'
READABLE = '（来源：泵轴BOM.xlsx · 总BOM · D30:G31）'


def test_citation_preserves_answer_and_readable_source():
    text = 'M16×45，8个。' + MARKER + '\n下一项。' + MARKER
    assert channel_text(text) == 'M16×45，8个。' + READABLE + '\n下一项。' + READABLE
    assert channel_text(channel_text(text)) == channel_text(text)


def test_windows_paths_braces_and_plain_text():
    assert channel_text(r':codex-file-citation{path="C:\tmp\BOM{新版}.xlsx"}') == '（来源：BOM{新版}.xlsx）'
    text = '普通正文、https://example.com、[文件](Z:/资料/BOM.xlsx)、[[NO_REPLY]]'
    assert channel_text(text) == text


@pytest.mark.parametrize('progress,prefix', [(False, ''), (True, ''), (True, '✍️正在处理中：')])
async def test_ilink_formats_before_chunking_without_repeating_progress_title(service, progress, prefix):
    user = 'ilink:first:peer'
    service.sources[user] = Source(user, 'Test', ilink_account='first')
    client = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    service.ilinks['first'] = client
    text = prefix + '长正文' * 400 + MARKER
    await service.send_reply(text, '', 'id', user, {'origin': 'ilink', 'context_token': 'token'}, progress=progress)
    sent = ''.join(call.args[1] for call in client.send.await_args_list)
    assert sent == ('✍️正在处理中：' if progress and not prefix else '') + channel_text(text)
    assert ':codex-file-citation' not in sent and 'Z:/' not in sent


@pytest.mark.parametrize('kind', ['delivery', 'progress'])
async def test_wecom_formats_before_chunking(service, kind):
    await service.deliver('正文' + MARKER, '来源：测试\n', 'id', record_kind=kind)
    assert service.bot.calls[-1][1] == '来源：测试\n正文' + READABLE
