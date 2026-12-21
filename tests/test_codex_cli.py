"""The relay must follow ChatGPT, not its own app-server or an unrelated CLI."""
from contextlib import nullcontext
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from agent_bridge.agents import codex_cli


def test_running_desktop_selects_latest_own_app_server(monkeypatch, tmp_path):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    app = tmp_path / 'OpenAI.Codex_26.1212.4238.0_x64__2p2nqsd0c76g0/app/ChatGPT.exe'
    cache = tmp_path / 'OpenAI/Codex/bin'

    def process(start, parent=app, owner='me', mode='app-server'):
        path = cache / str(start) / 'codex.exe'
        path.parent.mkdir(parents=True)
        path.touch()
        return SimpleNamespace(info={'name': 'codex.exe'}, exe=lambda: str(path),
            parent=lambda: SimpleNamespace(exe=lambda: str(parent)), username=lambda: owner,
            cmdline=lambda: [str(path), '-c', 'option', mode], create_time=lambda: start)

    processes = [process(1), process(2), process(3, 'python.exe'), process(4, 'node_repl.exe'),
                 process(5, mode='--remote'), process(6, owner='another'), process(7, 'ChatGPT.exe')]
    monkeypatch.setitem(sys.modules, 'psutil', SimpleNamespace(
        Process=lambda: SimpleNamespace(username=lambda: 'me'), process_iter=lambda attrs: processes,
        Error=RuntimeError))
    assert codex_cli._running_cli() == cache / '2/codex.exe'


def test_installed_package_uses_cli_not_launcher(monkeypatch, tmp_path):
    root = tmp_path / 'OpenAI.Codex_26.1215.2850.0_x64__2p2nqsd0c76g0'
    cli = root / 'app/resources/codex.exe'
    cli.parent.mkdir(parents=True)
    (root / 'app/Codex.exe').touch()
    packages = ['OpenAI.CodexPrimaryRuntime.v1', root.name]
    monkeypatch.setitem(sys.modules, 'winreg', SimpleNamespace(
        HKEY_CURRENT_USER=1, OpenKey=lambda _parent, key: nullcontext(key),
        QueryInfoKey=lambda key: (len(packages),), EnumKey=lambda key, i: packages[i],
        QueryValueEx=lambda key, name: (str(tmp_path / key), 1)))
    assert codex_cli._installed_cli() is None
    cli.touch()
    for version in ('26.912.1.0', '26.1212.4238.0', '26.1216.2580.0'):
        name = f'OpenAI.Codex_{version}_x64__2p2nqsd0c76g0'
        packages.insert(0, name)
        if version != '26.1216.2580.0':
            older = tmp_path / name / 'app/resources/codex.exe'
            older.parent.mkdir(parents=True)
            older.touch()
    assert codex_cli._installed_cli() == cli


def test_source_and_fallback_order(monkeypatch):
    monkeypatch.setattr(codex_cli, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setitem(sys.modules, 'codex_cli_bin', SimpleNamespace(bundled_codex_path=lambda: 'sdk'))
    monkeypatch.setattr(codex_cli, '_running_cli', lambda: Path('running'))
    monkeypatch.setattr(codex_cli, '_installed_cli', lambda: Path('installed'))
    assert codex_cli.resolve_codex_cli('sdk') == Path('sdk')
    assert codex_cli.resolve_codex_cli('desktop') == Path('running')
    monkeypatch.setattr(codex_cli, '_running_cli', lambda: None)
    assert codex_cli.resolve_codex_cli('desktop') == Path('installed')
    monkeypatch.setattr(codex_cli, '_installed_cli', lambda: None)
    assert codex_cli.desktop_codex_path() is None
    assert codex_cli.resolve_codex_cli('desktop') == Path('sdk')
    with pytest.raises(ValueError):
        codex_cli.resolve_codex_cli('unknown')
