"""Backend selection and the one set of live Bridge bindings."""
import asyncio
import json
import logging
from dataclasses import replace

import yaml

from agent_bridge.agents.codex import CodexAdapter, CodexAdapterSettings
from .history import write_json
from .sessions import Sessions

log = logging.getLogger(__name__)


def check_backend(settings):
    if settings.backend == 'opencode':
        from agent_bridge.agents.opencode_server import opencode_command
        opencode_command()


def make_adapter(settings, instructions=None, *, server=None, title=None):
    if settings.backend == 'opencode':
        from agent_bridge.agents.opencode import OpenCodeAdapter
        return OpenCodeAdapter(settings.working_directory, settings.active_model, instructions, server=server, title=title)
    return CodexAdapter(CodexAdapterSettings(
        model=settings.model, sandbox='full-access', approval_mode='never',
        base_instructions=instructions, project_id=settings.codex_project_id,
        cli_source=settings.codex_cli_source))


def reply_text(result, settings):
    return getattr(result.final_result, 'final_response', None) or settings.message('no_model_text')


async def reset_backend(settings, sessions, *, pinned_ids=()):
    """A backend change resets all conversations, not channel or briefing history."""
    if sessions.backend == settings.backend:
        return settings

    window = Sessions(settings.state_dir / 'wechat-window-session.json', settings.account)
    path = settings.state_dir / 'briefings/state.json'
    daily = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    daily_id = daily.pop('session_id', None)
    ids = set(sessions.bindings.values()) | set(window.bindings.values())
    ids.update(pinned_ids)
    ids.update(s.session_id for s in settings.sources if s.session_id)
    if daily_id:
        ids.add(daily_id)
    if ids:
        previous = make_adapter(replace(settings, backend=sessions.backend))
        try:
            for native_id in ids:
                try:
                    await asyncio.wait_for(previous.archive_session(native_id), 20)
                except Exception as exc:
                    log.warning('Backend switch: archive failed session=%s type=%s', native_id, type(exc).__name__)
        finally:
            await previous.close()

    if any(source.session_id for source in settings.sources):
        settings = replace(settings, sources=tuple(replace(s, session_id=None) for s in settings.sources))
        if settings.config_path:
            raw = yaml.safe_load(settings.config_path.read_text(encoding='utf-8'))
            for source in raw['sources']:
                source.pop('session_id', None)
            temporary = settings.config_path.with_suffix('.yaml.tmp')
            temporary.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding='utf-8')
            temporary.replace(settings.config_path)
    if daily_id:
        write_json(path, daily)
    if window.path.exists():
        window.save({}, settings.backend)
    log.info('Backend switched: %s -> %s, reset %d sessions', sessions.backend, settings.backend, len(ids))
    sessions.save({}, settings.backend)
    return settings
