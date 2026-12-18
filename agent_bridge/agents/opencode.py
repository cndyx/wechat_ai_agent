"""Bridge adapter for the native OpenCode v2 session and event API."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
from pathlib import Path
import re
from types import SimpleNamespace
from urllib.parse import quote

import httpx

from agent_bridge.models import NativeSession, ProviderRun, new_id
from agent_bridge.sessions.context import render_request_prompt
from .opencode_server import OpenCodeServer


def model_ref(model):
    provider, _, name = model.partition('/')
    name, _, variant = name.partition('#')
    return {'providerID': provider, 'id': name, **({'variant': variant} if variant else {})}


def prompt_body(text, attachments):
    files = [{'uri': Path(a.path).resolve().as_uri(), 'name': a.name or Path(a.path).name}
             for a in attachments if a.kind == 'image' and a.path]
    return {'text': text, 'files': files}


class OpenCodeAdapter:
    provider = 'opencode'
    supports_user_input = True

    def __init__(self, directory, model=None, instructions=None, *, server=None, title=None):
        self.server = server or OpenCodeServer(directory)
        self.owns_server = server is None
        self.model = model
        self.instructions = instructions
        self.title = title
        self.turns = {}

    async def _request(self, method, path, **kwargs):
        client = await self.server.connect()
        response = await client.request(method, '/api/' + path, **kwargs)
        response.raise_for_status()
        return response

    async def create_session(self, unified_session_id, working_directory, model=None):
        model = model or self.model
        # An untitled session triggers a separate title-generation model request.
        payload = {'location': {'directory': working_directory}, 'title': self.title or 'Bridge'}
        if model:
            payload['model'] = model_ref(model)
        response = await self._request('POST', 'session', json=payload)
        info = response.json()['data']
        return NativeSession(new_id('native'), unified_session_id, self.provider, info['id'],
                             working_directory, model=model)

    async def name_session(self, native_id, name):
        await self._request('PATCH', 'session/' + quote(native_id, safe=''), json={'title': name})

    async def archive_session(self, native_id):
        await self._request('PATCH', 'session/' + quote(native_id, safe=''), json={'archived': True})

    async def resume_session(self, native, *, unarchive=True):
        path = 'session/' + quote(native.native_session_id, safe='')
        response = await self._request('GET', path)
        if not unarchive:
            return
        info = response.json()['data']
        if info['time'].get('archived'):
            await self._request('PATCH', path, json={'archived': False})
        model = native.model or self.model
        if model:
            ref = model_ref(model)
            if any(info.get('model', {}).get(k) != v for k, v in ref.items()):
                await self._request('POST', path + '/model', json={'model': ref})
        if self.instructions:
            await self._request('PUT', 'experimental/' + path + '/instructions/entries/bridge',
                                json={'value': self.instructions})

    async def steer(self, job_id, content, attachments=()):
        path = self.turns.get(job_id)
        if not path:
            return False
        await self._request('POST', path + '/prompt', json=dict(prompt_body(content, attachments), delivery='steer'))
        return True

    async def _form(self, path, form, on_user_input):
        endpoint = path + '/form/' + form['id']
        fields = form['fields']
        if not on_user_input or any(f['type'] not in ('string', 'multiselect') or f.get('hidden') for f in fields):
            await self._request('DELETE', endpoint)
            return
        questions = []
        for field in fields:
            text = field.get('description') or field.get('title') or form['title']
            if field['type'] == 'multiselect':
                text += '（可多选，用逗号分隔）'
            questions.append({'id': field['key'], 'question': text, 'options': field.get('options', [])})
        result = await on_user_input({'questions': questions})
        answer = {}
        for field in fields:
            key = field['key']
            value = result['answers'][key]['answers'][0]
            options = {o['label']: o['value'] for o in field.get('options', [])}
            if field['type'] == 'multiselect':
                options.update({str(i): o['value'] for i, o in enumerate(field['options'], 1)})
                answer[key] = [options.get(v.strip(), v.strip()) for v in re.split('[,，、]', value) if v.strip()]
            else:
                answer[key] = options.get(value, value)
        await self._request('POST', endpoint + '/reply', json={'answer': answer})

    async def run(self, native, request, on_text_delta=None, on_progress=None, on_user_input=None):
        await self.resume_session(native)
        client = await self.server.connect()
        sid = native.native_session_id
        path = 'session/' + quote(sid, safe='')
        payload = prompt_body(render_request_prompt(request), request.input_attachments)
        # Subscribe before submitting so even a short response is observed.
        async with client.stream('GET', '/api/event', timeout=None) as events:
            events.raise_for_status()
            await self._request('POST', path + '/prompt', json=payload)
            self.turns[request.job_id] = path
            try:
                text = await self._reply(events, sid, path, on_text_delta, on_progress, on_user_input)
                return ProviderRun((), SimpleNamespace(final_response=text), sid)
            except asyncio.CancelledError:
                with suppress(httpx.HTTPError):
                    await self._request('POST', path + '/interrupt')
                raise
            finally:
                self.turns.pop(request.job_id, None)

    async def _reply(self, events, sid, path, on_text_delta, on_progress, on_user_input):
        texts = []
        using_tools = False
        async for line in events.aiter_lines():
            if not line.startswith('data:'):
                continue
            event = json.loads(line[5:])
            kind, data = event['type'], event.get('data', {})
            if kind == 'form.created':
                data = data['form']
            if data.get('sessionID') != sid:
                continue
            if kind == 'session.inbox.delivered':
                # Steered input starts a new answer within the same execution.
                texts.clear()
            elif kind == 'session.text.delta' and on_text_delta:
                await on_text_delta(data['delta'])
            elif kind == 'session.text.ended':
                texts.append(data['text'])
            elif kind == 'session.tool.called':
                using_tools = True
            elif kind == 'session.step.streamed' and using_tools:
                using_tools = False
                if texts and on_progress:
                    await on_progress('\n'.join(texts))
                texts.clear()
            elif kind == 'permission.asked':
                # Use OpenCode's configured tool rules. Never grant a local permission over chat.
                await self._request('POST', path + '/permission/' + data['id'] + '/reply',
                                    json={'decision': 'reject'})
            elif kind == 'form.created':
                await self._form(path, data, on_user_input)
            elif kind == 'session.execution.succeeded':
                return '\n'.join(texts)
            elif kind in ('session.execution.failed', 'session.execution.interrupted'):
                raise RuntimeError('OpenCode: ' + data.get('error', {}).get('type', kind))
        raise ConnectionError('OpenCode event stream closed')

    async def close(self):
        if self.owns_server:
            await self.server.close()
