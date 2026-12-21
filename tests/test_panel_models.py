import json
from subprocess import CalledProcessError
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_bridge.relay import panel_models


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.setitem(sys.modules, 'agent_bridge.agents.codex_cli',
                        SimpleNamespace(resolve_codex_cli=lambda source: f'{source}/codex.exe'))
    run = Mock()
    monkeypatch.setattr(panel_models.subprocess, 'run', run)
    return run


def test_picker_uses_bundled_cli_and_preserves_visible_order(cli):
    result = json.dumps({'models': [
        {'slug': 'new', 'display_name': 'Newest', 'visibility': 'list'},
        {'slug': 'internal', 'visibility': 'hide'},
        {'slug': 'alternate', 'visibility': 'list'},
    ]}).encode()
    cli.side_effect = [SimpleNamespace(stdout=b'codex-cli 0.177.4\n'), SimpleNamespace(stdout=result)]
    catalog = panel_models.read_catalog()
    assert catalog.models == ['new', 'alternate']
    assert catalog.cli_label == 'SDK 内置 · 0.177.4'
    assert catalog.cli_path == 'sdk/codex.exe'
    assert cli.call_args.args[0] == ['sdk/codex.exe', 'debug', 'models']
    assert cli.call_args.kwargs['creationflags'] == getattr(panel_models.subprocess, 'CREATE_NO_WINDOW', 0)


@pytest.mark.parametrize('fallback', [False, True])
def test_picker_matches_cli_version_and_models(cli, fallback):
    if fallback:
        sys.modules['agent_bridge.agents.codex_cli'].resolve_codex_cli = lambda source: 'sdk/codex.exe'
    cli.side_effect = [SimpleNamespace(stdout=b'codex-cli 0.179.0-alpha.5.1\n'),
                       SimpleNamespace(stdout=b'{"models":[{"slug":"gpt","visibility":"list"}]}')]
    catalog = panel_models.read_catalog(codex_cli_source='desktop')
    path = 'sdk/codex.exe' if fallback else 'desktop/codex.exe'
    assert catalog.models == ['gpt'] and catalog.cli_path == path
    assert catalog.cli_label.endswith('0.179.0-alpha.5.1')
    assert ('SDK 内置' in catalog.cli_label) == fallback
    assert [call.args[0] for call in cli.call_args_list] == [[path, '--version'], [path, 'debug', 'models']]


def test_picker_does_not_replace_a_failed_or_empty_catalog(cli):
    cli.side_effect = CalledProcessError(1, 'codex')
    with pytest.raises(CalledProcessError):
        panel_models.read_catalog()
    cli.side_effect = None
    cli.return_value.stdout = b'{"models":[]}'
    with pytest.raises(RuntimeError):
        panel_models.read_catalog()


def test_opencode_models_use_workspace_and_provider_ids(cli, monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, 'agent_bridge.agents.opencode_server',
                        SimpleNamespace(opencode_command=lambda: ['opencode.exe']))
    cli.return_value.stdout = b'first/small\r\n\nsecond/vendor/model\n'
    assert panel_models.read_catalog('opencode', tmp_path).models == ['first/small', 'second/vendor/model']
    assert cli.call_args.args[0] == ['opencode.exe', 'models', '--standalone']
    assert cli.call_args.kwargs['cwd'] == tmp_path
    cli.return_value.stdout = b'No available models'
    with pytest.raises(RuntimeError):
        panel_models.read_catalog('opencode', tmp_path)
