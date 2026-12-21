from __future__ import annotations

import re
from urllib.parse import unquote


def split_text(text: str, limit: int = 1800) -> list[str]:
    """Bound each UTF-8 payload and never split a Unicode character."""
    parts, current, size = [], [], 0
    for char in text:
        n = len(char.encode("utf-8"))
        if n > limit:
            raise ValueError("Byte limit too small")
        if size + n > limit:
            parts.append("".join(current)); current, size = [], 0
        current.append(char); size += n
    if current:
        parts.append("".join(current))
    return parts


_FILE_CITATION = re.compile(r':codex-file-citation\{(?:[^"{}]|"(?:\\.|[^"\\])*")*\}')
_CITATION_FIELD = re.compile(r'(\w+)="((?:\\.|[^"\\])*)"')


def channel_text(text: str, settings=None) -> str:
    """Render desktop file citations for text-only chat channels before splitting."""
    def citation(match):
        fields = dict(_CITATION_FIELD.findall(match[0]))
        # Paths may contain either slash style; do not decode sequences such as \t.
        path = fields.get('path', '').replace('\\', '/')
        name = path.rstrip('/').rsplit('/', 1)[-1]
        if not name:
            return ''
        details = [name, fields.get('sheet', ''), fields.get('range', '')]
        reference = ' · '.join(value for value in details if value)
        if settings:
            return settings.message('file_citation', file=dict(reference=reference))
        return '（来源：' + reference + '）'
    return _FILE_CITATION.sub(citation, text)


_OUTPUT_FILE = re.compile(r'\[\[FILE:(.*?)\]\]')
_MARKDOWN_IMAGE = re.compile(r'!\[(?:\\.|[^\]\r\n])*\]\(\s*(<[^>\r\n]+>|(?:[^()\r\n]|\([^()\r\n]*\))*)\s*\)')


def output_files(text: str):
    """Extract delivery markers, output citations and local Markdown images."""
    paths = []
    def add(path):
        path = path.strip()
        if path and path not in paths:
            paths.append(path)
        return ''
    def citation(match):
        fields = dict(_CITATION_FIELD.findall(match[0]))
        return add(fields['path']) if fields.get('purpose') == 'output' and fields.get('path') else match[0]
    def markdown_image(match):
        from .ilink import attachment_kind
        path = match[1].strip()
        if path.startswith('<') and path.endswith('>'):
            path = path[1:-1]
        else:
            path = re.sub(r'\s+"[^"\r\n]*"$', '', path)
        # Only absolute local paths; leave web images and ordinary links as text.
        if not re.match(r'^(?:[A-Za-z]:[\\/]|/(?!/))', path):
            return match[0]
        path = unquote(path)
        return add(path) if attachment_kind(path) == 'image' else match[0]
    text = _FILE_CITATION.sub(citation, text)
    text = _OUTPUT_FILE.sub(lambda m: add(m[1]), text)
    return _MARKDOWN_IMAGE.sub(markdown_image, text), paths
