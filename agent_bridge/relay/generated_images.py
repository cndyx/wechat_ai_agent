"""Extract completed Codex image outputs; reuse saved files when available."""
import base64
import hashlib
import logging
from io import BytesIO
from pathlib import Path

from agent_bridge.parsers.base import to_plain

log = logging.getLogger(__name__)


def generated_images(result, directory):
    paths = []
    for raw in result.raw_events:
        item = getattr(raw, 'root', raw)
        kind = item.get('type') if isinstance(item, dict) else getattr(item, 'type', None)
        if kind != 'imageGeneration':
            continue
        item = to_plain(item)
        if item.get('status') != 'completed' or item.get('failure'):
            continue
        try:
            saved = item.get('savedPath') or item.get('saved_path')
            if saved and Path(saved).is_file():
                path = Path(saved).resolve()
            else:
                encoded = item.get('result') or ''
                if encoded.startswith('data:'):
                    encoded = encoded.split(',', 1)[1]
                if not encoded:
                    raise ValueError('Completed image has no accessible file or inline data')
                payload = base64.b64decode(encoded, validate=True)
                from PIL import Image
                with Image.open(BytesIO(payload)) as image:
                    suffix = (image.format or 'PNG').lower()
                directory = Path(directory)
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / (hashlib.sha256(payload).hexdigest() + '.' + suffix)
                path.write_bytes(payload)
                path = path.resolve()
            if str(path) not in paths:
                paths.append(str(path))
        except Exception as exc:
            log.warning('Codex generated image unavailable: item=%s type=%s detail=%s',
                        item.get('id'), type(exc).__name__, str(exc))
    return paths
