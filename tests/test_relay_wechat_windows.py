import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import yaml

from agent_bridge.relay import wechat_windows as windows
from agent_bridge.relay.settings import Source, load


def test_targets_only_bound_personal_and_configured_groups():
    sources = [Source('wxid_a', '甲', reply_to='ilink:first:a'), Source('wxid_b', '乙'),
               Source('ilink:first:a', '聊天'), Source('wecom:c', '企微'), Source('1@chatroom', '群')]
    assert windows.window_targets(sources) == {'wxid_a': '甲', '1@chatroom': '群'}


def test_refresh_and_match_whole_display_name(monkeypatch):
    titles = {'甲（公司）', '群'}
    monkeypatch.setattr(windows, '_window_titles', lambda: (titles, True))
    targets = {'wxid_a': '甲', '1@chatroom': '群'}
    db = Mock()
    db.nickname_map.side_effect = [{'wxid_a': '甲（公司）', '1@chatroom': '群'},
                                   {'wxid_a': '甲', '1@chatroom': '群'}]
    assert windows.inspect_windows(db, targets) == ({}, True)
    assert windows.inspect_windows(db, targets) == ({'wxid_a': '甲'}, True)
    assert all(call.kwargs == {'refresh': True} for call in db.nickname_map.call_args_list)


def test_duplicate_or_unknown_name_never_counts_as_a_match(monkeypatch):
    monkeypatch.setattr(windows, '_window_titles', lambda: (set('甲乙丙丁'), True))
    db = Mock()
    db.nickname_map.return_value = {'a': '甲', 'b': '甲', 'c': '丙', 'other@openim': '丙', 'd': 'd'}
    missing, _ = windows.inspect_windows(db, {'a': '甲', 'b': '乙', 'c': '丙', 'd': '丁'})
    assert missing == {'a': '甲（绑定显示名重复）', 'b': '甲（绑定显示名重复）', 'd': '丁（未找到微信显示名）'}
    assert windows.inspect_windows(db, {'a': '甲', 'b': '乙'}, {'a'})[0] == {'a': '甲（绑定显示名重复）'}


def test_enum_filters_process_main_and_hidden_windows_without_foreground_checks(monkeypatch):
    monkeypatch.setattr(windows.psutil, 'process_iter', lambda attrs: [
        SimpleNamespace(pid=1, info={'name': 'Weixin.exe'}), SimpleNamespace(pid=2, info={'name': 'other.exe'})])
    gui = SimpleNamespace(EnumWindows=lambda visit, arg: [visit(i, arg) for i in range(5)],
                          IsWindowVisible=lambda i: i != 3,
                          GetClassName=lambda i: 'Qt51514QWindowIcon' if i != 4 else 'Popup',
                          GetWindowText=lambda i: ['微信', '甲', '乙', '丙', '丁'][i])
    monkeypatch.setitem(sys.modules, 'win32gui', gui)
    monkeypatch.setitem(sys.modules, 'win32process', SimpleNamespace(
        GetWindowThreadProcessId=lambda i: (22, 2 if i == 2 else 1)))
    monkeypatch.setattr(windows, '_on_desktop', lambda hwnd: False)
    assert windows._window_titles() == ({'甲'}, 0)


def test_command_reads_only_cached_configured_names(config, monkeypatch, capsys):
    path, raw = config
    raw['group_reply_to'] = 'ilink:first:test'
    raw['sources'][0]['reply_to'] = 'ilink:first:test'
    raw['sources'].extend([dict(conversation='ilink:first:test', label='私聊', ilink_account='first'),
                           dict(conversation='1@chatroom', label='群', prefix='/ai')])
    path.write_text(yaml.safe_dump(raw), encoding='utf8')
    cache = load(path).state_dir / 'database-cache'
    cache.mkdir(parents=True)
    db = sqlite3.connect(cache / 'contact__contact.db')
    db.execute('CREATE TABLE contact (username, remark, nick_name)')
    db.executemany('INSERT INTO contact VALUES (?,?,?)', [
        ('wxid_test', '新备注', '旧昵称'), ('1@chatroom', '', '群名'), ('other', '未接入', '')])
    db.commit()
    db.close()
    monkeypatch.delenv('WECOM_BOT_SECRET')
    monkeypatch.setattr(windows, '_window_titles', lambda: ({'群名', '旧昵称'}, True))
    monkeypatch.setattr(windows, '_on_desktop', lambda hwnd: True)
    windows.main(['--config', str(path)])
    assert capsys.readouterr().out.splitlines() == ['未匹配  测试来源  新备注', '已匹配  群  群名']
    args = ['--config', str(path), '--pending']
    with windows.maintenance_targets(cache.parent, {'1@chatroom': '群'}):
        windows.main(args)
        assert capsys.readouterr().out.splitlines() == ['已匹配  群  群名']
    windows.main(args)
    assert capsys.readouterr().out.strip() == '没有待处理的来图会话。'
