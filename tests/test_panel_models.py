import json
from subprocess import CalledProcessError
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_bridge.relay import panel_models


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.setitem(sys.modules, 'codex_cli_bin', SimpleNamespace(bundled_codex_path=lambda: 'sdk/codex.exe'))
    run = Mock()
    monkeypatch.setattr(panel_models.subprocess, 'run', run)
    return run


def test_picker_uses_bundled_cli_and_preserves_visible_order(cli):
    cli.return_value.stdout = json.dumps({'models': [
        {'slug': 'new', 'display_name': 'Newest', 'visibility': 'list'},
        {'slug': 'internal', 'visibility': 'hide'},
        {'slug': 'alternate', 'visibility': 'list'},
    ]}).encode()
    assert panel_models.list_models() == ['new', 'alternate']
    assert cli.call_args.args[0] == ['sdk/codex.exe', 'debug', 'models']
    assert cli.call_args.kwargs['creationflags'] == getattr(panel_models.subprocess, 'CREATE_NO_WINDOW', 0)


def test_picker_does_not_replace_a_failed_or_empty_catalog(cli):
    cli.side_effect = CalledProcessError(1, 'codex')
    with pytest.raises(CalledProcessError):
        panel_models.list_models()
    cli.side_effect = None
    cli.return_value.stdout = b'{"models":[]}'
    with pytest.raises(RuntimeError):
        panel_models.list_models()


def test_opencode_models_use_workspace_and_provider_ids(cli, monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, 'agent_bridge.agents.opencode_server',
                        SimpleNamespace(opencode_command=lambda: ['opencode.exe']))
    cli.return_value.stdout = b'first/small\r\n\nsecond/vendor/model\n'
    assert panel_models.list_models('opencode', tmp_path) == ['first/small', 'second/vendor/model']
    assert cli.call_args.args[0] == ['opencode.exe', 'models', '--standalone']
    assert cli.call_args.kwargs['cwd'] == tmp_path
    cli.return_value.stdout = b'No available models'
    with pytest.raises(RuntimeError):
        panel_models.list_models('opencode', tmp_path)
