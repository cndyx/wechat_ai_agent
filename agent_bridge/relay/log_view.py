"""Small display helpers; the original log stays unchanged."""
import json
import re

WINDOW_CHECK = re.compile(r'WeChat (SDK )?window check: (?:requested|targets)=(\d+) missing=(\d+)')

REPLACEMENTS = [
    ('WeChat SDK window maintenance failed: type=', '微信 SDK 补窗失败：'),
    ('WeChat window inspection failed: type=', '微信窗口检查失败：'),
    ('WeChat window maintenance started: session=', '微信窗口运维会话已启动：'),
    ('WeChat window maintenance turn finished: session=', '微信窗口运维会话本轮结束：'),
    ('WeChat window maintenance failed: type=', '微信窗口运维失败：'),
    ('WeChat window maintenance deferred: main window unavailable, missing=', '微信主窗口不可用，暂缓补窗，缺少窗口数：'),
    ('iLink CC delivery:', 'iLink 抄送：'),
    ('iLink request failed:', 'iLink 请求失败：'), ('iLink reset all:', 'iLink 全员重置：'),
    ('Source configuration applied:', '来源配置已热更新：'),
    ('Source configuration not applied:', '来源配置未应用：'),
    ('Personal binding saved:', '私聊出口绑定成功：'), ('Personal binding rejected:', '私聊出口绑定失败：'),
    ('Reply processing:', '正在处理：'), ('Reply failed:', '处理失败：'),
    ('iLink cursor save failed:', 'iLink 读取位置保存失败：'),
    ('iLink image delivery:', 'iLink 图片发送：'), ('iLink file delivery:', 'iLink 文件发送：'),
    ('iLink delivery:', 'iLink 发送：'), ('WeCom delivery:', '企微发送：'),
    ('Personal context queued:', '个微私聊已暂存：'),
    ('Personal context submitted:', '个微背景已提交：'),
    ('Private batch queued:', '私聊消息已合并：'),
    ('Management command failed:', '指令处理失败：'),
    ('Session reset failed:', '对话重置失败：'), ('Session reset:', '对话已重置：'),
    ('WeCom suppressed:', '无需回复：'), ('Media unavailable:', '附件不可读：'),
    ('WeCom followup queued:', '企微追问已接收：'), ('WeCom followup ignored:', '企微追问未接入：'),
    ('iLink welcome save failed:', 'iLink 首次接入记录保存失败：'),
    ('iLink welcome unavailable:', 'iLink 首次接入记录不可用：'),
    ('Welcome incomplete:', '私聊问候未完成：'), ('mode=welcome', '私聊问候'),
    ('mode=explicit', '用户请求'), ('mode=idle_review', '群静默巡检'), ('mode=wecom_followup', '企微引用追问'),
    ('kind=progress', '进度消息'), ('kind=delivery', '回复消息'),
    ('status=sent', '发送成功'), ('status=failed', '发送失败'), ('status=unknown', '发送结果未知'),
    ('code=None', ''), ('reason=conversation_busy', 'Codex 对话被占用'),
    ('reason=no_reply', '模型选择静默'), ('reason=empty_review', '模型未输出'),
    ('; resubmit manually', '；请手动重新提交'), ('; retry manually', '；请手动重试'),
    ('WeCom bot authenticated', '企微机器人认证成功'),
    ('WeCom bot disconnected', '企微连接断开'), ('iLink ready:', 'iLink 已就绪：'),
    ('Relay ready:', 'Bridge 已就绪：'),
]


def _window_check(match):
    sdk, count, missing = match.groups()
    label = '微信 SDK 窗口复查' if sdk else '微信窗口检查'
    result = '全部匹配' if missing == '0' else f'仍缺 {missing} 个'
    return f'{label}：共 {count} 个，{result}'


def readable(line):
    line = WINDOW_CHECK.sub(_window_check, line)
    for before, after in REPLACEMENTS:
        line = line.replace(before, after)
    return line.rstrip()


def abnormal(line):
    check = WINDOW_CHECK.search(line)
    if check and check[3] != '0':
        return True
    return any(s in line for s in (' ERROR ', ' WARNING ', 'failed', 'status=unknown',
                                   'disconnected', 'Media unavailable'))


def log_text(text, keyword='', errors_only=False, raw=False):
    # Keep traceback continuations with their matching parent entry.
    entries = []
    for line in text.splitlines():
        if re.match(r'^\d{4}-\d\d-\d\d ', line) or not entries:
            entries.append(line)
        else:
            entries[-1] += '\n' + line
    return '\n'.join(entry if raw else readable(entry) for entry in entries
        if (not errors_only or abnormal(entry))
        and (not keyword or keyword.casefold() in (entry + readable(entry)).casefold()))


def recent_activity(text):
    tasks = {}
    sources = {}
    for index, line in enumerate(text.splitlines()):
        body = re.sub(r'^\S+ \S+ \w+ ', '', line)
        if body.startswith(('WeChat SDK window ', 'WeChat window ')):
            # Window events have no message ID. A finished turn is not proof of a match.
            tasks[index] = f'{line[:19]}  |  个人微信\n{readable(body)}'
            continue
        match = re.search(r'\bid=([^\s]+)', line)
        if not match:
            continue
        task = match[1]
        source_match = re.search(r' source=("(?:[^"\\]|\\.)*")', line)
        if source_match:
            try:
                sources[task] = json.loads(source_match[1])
            except ValueError:
                pass
        body = re.sub(r' source="(?:[^"\\]|\\.)*"', '', body)
        body = re.sub(r'\bid=[^\s]+ ?', '', body)
        tasks.pop(task, None)
        source = sources.get(task, '来源未记录')
        tasks[task] = f'{line[:19]}  |  {source}  |  任务 {task}\n{readable(body)}'
    return '\n\n'.join(list(tasks.values())[-12:][::-1]) or '暂无处理记录'
