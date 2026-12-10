"""Small display helpers; the original log stays unchanged."""
import json
import re

REPLACEMENTS = [
    ('iLink CC delivery:', 'iLink 抄送：'),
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


def readable(line):
    for before, after in REPLACEMENTS:
        line = line.replace(before, after)
    return line.rstrip()


def abnormal(line):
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
    for line in text.splitlines():
        match = re.search(r'\bid=([^\s]+)', line)
        if not match:
            continue
        task = match[1]
        source_match = re.search(r' source=("(?:[^"\\]|\\.)*")', line)
        source = tasks.get(task, ('', '来源未记录', ''))[1]
        if source_match:
            try:
                source = json.loads(source_match[1])
            except ValueError:
                pass
        body = re.sub(r'^\S+ \S+ \w+ ', '', line)
        body = re.sub(r' source="(?:[^"\\]|\\.)*"', '', body)
        body = re.sub(r'\bid=[^\s]+ ?', '', body)
        tasks.pop(task, None)
        tasks[task] = (line[:19], source, readable(body))
    return '\n\n'.join(f'{time}  |  {source}  |  任务 {task}\n{body}'
        for task, (time, source, body) in list(tasks.items())[-12:][::-1]) or '暂无处理记录'
