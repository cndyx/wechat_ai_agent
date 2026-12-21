"""Switching model backends resets pins and bindings without mixing session IDs."""
import json
from unittest.mock import AsyncMock

import pytest

from agent_bridge.relay.panel_control import PanelControl
from agent_bridge.relay.sessions import Sessions


@pytest.fixture
def panel(config, monkeypatch):
    control = PanelControl(config[0])
    monkeypatch.setattr(control, 'processes', lambda: [])
    monkeypatch.setattr('agent_bridge.agents.opencode_server.opencode_command', lambda: ['opencode'])
    adapters = {'codex': AsyncMock(), 'opencode': AsyncMock()}
    monkeypatch.setattr('agent_bridge.relay.backend.make_adapter',
                        lambda settings, *a, **kw: adapters[settings.backend])
    return control, adapters


def test_panel_switch_resets_both_directions_and_clears_pinned_ids(panel):
    control, adapters = panel
    settings = control.settings()
    sessions = settings.state_dir / 'sessions.json'
    daily = settings.state_dir / 'briefings/state.json'
    daily.parent.mkdir(parents=True)
    for old, new in [('codex', 'opencode'), ('opencode', 'codex')]:
        raw = control.read()
        raw['sources'][1:] = [dict(conversation='ilink:team:staff', ilink_account='team', label='员工 iLink')]
        raw['daily_briefing'] = {'time': '', 'recipients': ['ilink:team:staff']}
        raw['sources'][0]['session_id'] = old + '-chat'
        control.save(raw)
        daily.write_text(json.dumps({'session_id': old + '-daily', 'cutoff': 'keep'}), encoding='utf-8')
        control.save({**control.read(), 'backend': new})
        assert 'session_id' not in control.read()['sources'][0]
        assert Sessions(sessions, settings.account).backend == new
        snapshot = control.snapshot()
        assert snapshot['backend'] == new and not snapshot['bindings']
        assert snapshot['briefing'] == {'cutoff': 'keep'}
        assert {c.args[0] for c in adapters[old].archive_session.await_args_list} == {old + '-chat', old + '-daily'}


def test_opencode_panel_archives_only_its_own_session_on_reset_or_removal(panel):
    control, adapters = panel
    control.save({**control.read(), 'backend': 'opencode'})
    raw = control.read()
    raw['sources'].append({'conversation': 'wxid_other', 'label': 'Other'})
    control.save(raw)
    settings = control.settings()
    sessions = Sessions(settings.state_dir / 'sessions.json', settings.account)
    sessions.bind('wxid_test', 'ses_one')
    sessions.bind('wxid_other', 'ses_two')
    assert '仅 Codex' in control.session_access('wxid_test', release=True)
    control.reset_session('wxid_test')
    assert control.bindings() == {'wxid_other': 'ses_two'}
    adapters['opencode'].archive_session.assert_awaited_once_with('ses_one')
    raw['sources'].pop()
    control.save(raw)
    assert not control.bindings()
    adapters['opencode'].archive_session.assert_awaited_with('ses_two')
    adapters['codex'].archive_session.assert_not_awaited()


def test_missing_opencode_keeps_live_backend_and_sessions(panel, monkeypatch):
    control, adapters = panel
    settings = control.settings()
    Sessions(settings.state_dir / 'sessions.json', settings.account).bind('wxid_test', 'keep')
    def missing():
        raise FileNotFoundError('opencode')
    monkeypatch.setattr('agent_bridge.agents.opencode_server.opencode_command', missing)
    monkeypatch.setattr(control, 'stop', lambda: pytest.fail('stopped the running service'))
    with pytest.raises(FileNotFoundError):
        control.save_restart({**control.read(), 'backend': 'opencode'})
    assert control.settings().backend == 'codex'
    assert control.bindings() == {'wxid_test': 'keep'}
    adapters['codex'].archive_session.assert_not_awaited()


def test_switch_uses_the_chosen_state_directory(panel):
    control, adapters = panel
    previous = control.settings()
    original = Sessions(previous.state_dir / 'sessions.json', previous.account)
    original.bind('wxid_test', 'old-directory')
    control.save({**control.read(), 'state_dir': 'new-state', 'backend': 'opencode'})
    assert not control.bindings()
    assert Sessions(original.path, original.account).get('wxid_test') == 'old-directory'
    adapters['codex'].archive_session.assert_not_awaited()
