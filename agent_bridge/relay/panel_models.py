"""Read the model picker from the CLI bundled with Bridge's Codex SDK."""
from __future__ import annotations

import json
import subprocess


def list_models() -> list[str]:
    from codex_cli_bin import bundled_codex_path

    result = subprocess.run(
        [str(bundled_codex_path()), 'debug', 'models'],
        capture_output=True, check=True, timeout=15,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    catalog = json.loads(result.stdout)['models']
    models = [entry['slug'] for entry in catalog if entry['visibility'] == 'list']
    if not models:
        raise RuntimeError('Codex CLI 未返回可选模型')
    return models
