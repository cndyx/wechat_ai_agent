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


def test_wechat_window_results_support_both_search_languages_and_errors_only():
    matched = '2026-12-16 22:17:08,294 INFO WeChat SDK window check: requested=1 missing=0'
    missing = '2026-12-16 22:18:00,002 INFO WeChat SDK window check: requested=3 missing=2'
    text = matched + '\n' + missing
    assert log_text(text, '全部匹配', raw=True) == matched
    assert '微信 SDK 窗口复查：共 3 个，仍缺 2 个' in log_text(text, 'missing=2')
    assert log_text(text, errors_only=True, raw=True) == missing
    assert log_text(text, '窗口复查') == log_text(text, 'wechat sdk window check')
    assert log_text(text, raw=True) == text


def test_recent_window_events_do_not_require_task_ids_or_imply_a_successful_repair():
    text = '\n'.join([
        '2026-12-16 22:16:59,003 INFO WeChat SDK window check: requested=1 missing=0',
        '2026-12-16 22:17:01,001 ERROR WeChat window inspection failed: type=ValueError',
        '2026-12-16 22:17:02,002 WARNING WeChat SDK window maintenance failed: type=RuntimeError',
        '2026-12-16 22:17:03,003 INFO WeChat SDK window check: requested=2 missing=1',
        '2026-12-16 22:17:04,004 INFO WeChat window maintenance started: session=abc',
        '2026-12-16 22:17:05,005 INFO WeChat window maintenance turn finished: session=abc',
        '2026-12-16 22:17:06,006 ERROR WeChat window maintenance failed: type=TimeoutError',
    ])
    result = recent_activity(text)
    assert '微信窗口检查失败：ValueError' in result and '微信 SDK 补窗失败：RuntimeError' in result
    assert result.index('微信窗口运维失败：TimeoutError') < result.index('本轮结束：abc')
    assert result.index('会话已启动：abc') < result.index('仍缺 1 个')
    assert result.count('全部匹配') == 1 and '任务 ' not in result
    errors = log_text(text, errors_only=True)
    assert '仍缺 1 个' in errors and '本轮结束' not in errors


def test_legacy_window_checks_and_message_activity_share_recent_limit():
    text = '\n'.join(f'2026-12-16 22:17:{i:02},010 INFO WeChat window check: targets=7 missing=0'
                     for i in range(13))
    text += '\n2026-12-16 22:17:13,011 INFO Reply processing: id=1 source="测试" mode=explicit'
    result = recent_activity(text)
    assert result.count('微信窗口检查') == 11 and '22:17:01' not in result
    assert result.startswith('2026-12-16 22:17:13  |  测试  |  任务 1')
