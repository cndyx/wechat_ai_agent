from agent_bridge.relay.log_view import recent_activity, log_text


def test_recent_task_status_keeps_source_and_distinguishes_progress():
    text = '\n'.join([
        '2026-12-04 10:00:00,001 INFO iLink ready: account=default',
        '2026-12-04 10:00:01,001 INFO Reply processing: id=abc source="测试私聊" mode=explicit',
        '2026-12-04 10:00:02,001 INFO iLink delivery: id=abc kind=progress status=sent code=None',
    ])
    result = recent_activity(text)
    assert '测试私聊' in result and '进度消息' in result
    assert result.count('任务 abc') == 1 and 'ready' not in result
    result = recent_activity(text + '\n2026-12-04 10:00:03,001 INFO iLink delivery: id=abc kind=delivery status=failed code=429')
    assert '回复消息' in result and '发送失败' in result and '429' in result


def test_filter_keeps_traceback_and_supports_translated_search():
    text = '2026-12-04 10:00:00,001 INFO Reply processing: id=a\n2026-12-04 10:00:01,001 ERROR Reply failed: id=a\nTraceback details\nValueError: example'
    result = log_text(text, '处理失败', True)
    assert 'Traceback details' in result and '正在处理' not in result
    assert log_text(text, raw=True) == text
    assert log_text(text, 'missing') == ''
