"""Read the selected engine's model catalog from its local CLI."""
from __future__ import annotations

from dataclasses import dataclass
import json
import subprocess


@dataclass
class ModelCatalog:
    models: list[str]
    cli_label: str = ''
    cli_path: str = ''


def _output(command, cwd=None):
    result = subprocess.run(
        command, cwd=cwd, capture_output=True, check=True, timeout=30,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    return result.stdout.decode('utf-8')


def read_catalog(backend='codex', directory=None, codex_cli_source='sdk') -> ModelCatalog:
    if backend == 'opencode':
        from agent_bridge.agents.opencode_server import opencode_command
        lines = _output([*opencode_command(), 'models', '--standalone'], directory).splitlines()
        catalog = ModelCatalog([line.strip() for line in lines if '/' in line and len(line.split()) == 1])
    else:
        from agent_bridge.agents.codex_cli import resolve_codex_cli
        path = str(resolve_codex_cli(codex_cli_source))
        version = _output([path, '--version']).strip().removeprefix('codex-cli ')
        origin = 'SDK 内置'
        if codex_cli_source == 'desktop':
            origin = '桌面端' if path != str(resolve_codex_cli('sdk')) else '未找到桌面端，使用 SDK 内置'
        entries = json.loads(_output([path, 'debug', 'models']))['models']
        models = [entry['slug'] for entry in entries if entry['visibility'] == 'list']
        catalog = ModelCatalog(models, f'{origin} · {version}', path)
    if not catalog.models:
        raise RuntimeError('CLI 未返回可选模型')
    return catalog
