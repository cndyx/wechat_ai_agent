"""Choose the local Codex CLI shared by the relay and its model picker."""
from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import re
import sys


_PACKAGE = re.compile(r'OpenAI\.Codex_(\d+\.\d+\.\d+\.\d+)_[^_]+__2p2nqsd0c76g0')


def _running_cli() -> Path | None:
    import psutil

    owner = psutil.Process().username()
    cache = Path(os.environ.get('LOCALAPPDATA', '')) / 'OpenAI/Codex/bin'
    candidates = []
    for process in psutil.process_iter(['name']):
        if (process.info['name'] or '').lower() != 'codex.exe':
            continue
        try:
            parent = process.parent()
            app = Path(parent.exe()) if parent else None
            if not app or not app.match('app/ChatGPT.exe') or not _PACKAGE.fullmatch(app.parent.parent.name):
                continue
            if process.username() != owner or 'app-server' not in process.cmdline():
                continue
            path = Path(process.exe())
            # ChatGPT can run a cached copy while the Store already has a newer package.
            if path.parent.parent != cache and path != app.parent / 'resources/codex.exe':
                continue
            if path.is_file():
                candidates.append((process.create_time(), path))
        except (psutil.Error, OSError):
            continue
    return max(candidates)[1] if candidates else None


def _installed_cli() -> Path | None:
    import winreg

    repository = r'Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages'
    candidates = []
    with suppress(OSError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, repository) as packages:
        for index in range(winreg.QueryInfoKey(packages)[0]):
            with suppress(OSError):
                name = winreg.EnumKey(packages, index)
                if not (match := _PACKAGE.fullmatch(name)):
                    continue
                with winreg.OpenKey(packages, name) as key:
                    root = Path(winreg.QueryValueEx(key, 'PackageRootFolder')[0])
                # app/Codex.exe is the launcher, not the CLI.
                path = root / 'app/resources/codex.exe'
                if path.is_file():
                    candidates.append((tuple(map(int, match[1].split('.'))), path))
    return max(candidates)[1] if candidates else None


def desktop_codex_path() -> Path | None:
    if sys.platform == 'win32':
        return _running_cli() or _installed_cli()
    return None


def resolve_codex_cli(source: str) -> Path:
    if source == 'desktop':
        path = desktop_codex_path()
        if path:
            return path
    elif source != 'sdk':
        raise ValueError(f'未知的 Codex CLI 来源：{source}')
    from codex_cli_bin import bundled_codex_path

    return Path(bundled_codex_path())
