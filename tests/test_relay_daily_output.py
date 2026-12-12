from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent_bridge.models import ProviderRun


async def test_generation_omits_progress_and_keeps_final_on_each_run(daily):
    briefing, _, adapter = daily
    briefing.progress_sender = AsyncMock()
    briefing.settings = replace(briefing.settings, added_prompts=replace(
        briefing.settings.added_prompts, daily_request='自定义汇总要求'))
    calls = []

    async def run(native, request, **kwargs):
        range_path = Path(request.prompt.split('范围清单：')[1].strip())
        assert range_path.exists()
        calls.append((request, kwargs))
        if kwargs.get('on_progress'):
            await kwargs['on_progress']('阶段进度')
        return ProviderRun((), SimpleNamespace(final_response='简报最终正文'), native.native_session_id)

    adapter.run = run
    for _ in range(2):
        _, text = await briefing.generate()
        assert text == '简报最终正文'
        assert Path(briefing.state['report']).read_text(encoding='utf-8') == text
        request, kwargs = calls[-1]
        assert 'on_progress' not in kwargs
        assert request.prompt.startswith('自定义汇总要求\n')
        assert '本轮先读取角色提示词指定的当前业务技能，按其中的每日总结流程执行。' in request.prompt
        assert not Path(request.prompt.split('范围清单：')[1].strip()).exists()
        assert 'range_file' not in briefing.state
    briefing.progress_sender.assert_not_awaited()
    assert adapter.created == ['daily-briefing']


async def test_user_followup_still_forwards_progress_and_returns_final(daily):
    briefing, history, adapter = daily
    briefing.progress_sender = AsyncMock()
    await briefing.generate()
    history.append('received', event_id='pending-followup')
    pending = history.path.read_bytes()

    async def run(native, request, **kwargs):
        assert briefing.state['report'] in request.prompt
        assert str(history.path) in request.prompt
        await kwargs['on_progress']('正在核对来源记录。')
        return ProviderRun((), SimpleNamespace(final_response='追问答复'), native.native_session_id)

    adapter.run = run
    text = await briefing.respond('followup', dict(sender='operator', content='核对这一项'))
    assert text == '追问答复'
    assert history.path.read_bytes() == pending
    briefing.progress_sender.assert_awaited_once_with('正在核对来源记录。', 'followup')
