"""Read the selected engine's model catalog from its local CLI."""
from __future__ import annotations

import json
import subprocess


def list_models(backend='codex', directory=None) -> list[str]:
    if backend == 'opencode':
        from agent_bridge.agents.opencode_server import opencode_command
        command = [*opencode_command(), 'models', '--standalone']
    else:
        from codex_cli_bin import bundled_codex_path
        command = [str(bundled_codex_path()), 'debug', 'models']

    result = subprocess.run(
        command, cwd=directory if backend == 'opencode' else None,
        capture_output=True, check=True, timeout=30,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if backend == 'opencode':
        lines = result.stdout.decode('utf-8').splitlines()
        models = [line.strip() for line in lines if '/' in line and len(line.split()) == 1]
    else:
        catalog = json.loads(result.stdout)['models']
        models = [entry['slug'] for entry in catalog if entry['visibility'] == 'list']
    if not models:
        raise RuntimeError('CLI 未返回可选模型')
    return models
