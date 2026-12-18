"""Persist only contact-to-session bindings, never messages or pending replies."""
import json
from pathlib import Path


class Sessions:
    def __init__(self, path: Path, account: str):
        self.path, self.account = path, account
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
            "account": account, "sessions": {}}
        if data.get("account") != account:
            raise ValueError("Use a separate state directory for each WeChat account")
        self.backend = data.get("backend", "codex")
        self.bindings = data["sessions"]
        if not isinstance(self.bindings, dict) or not all(
                isinstance(k, str) and isinstance(v, str) and v for k, v in self.bindings.items()):
            raise ValueError("Invalid saved sessions")

    def get(self, source):
        return self.bindings.get(source)

    def save(self, bindings, backend):
        from .history import write_json
        data = {"account": self.account, "sessions": bindings}
        if backend != "codex":
            data["backend"] = backend
        write_json(self.path, data)
        self.bindings, self.backend = bindings, backend

    def bind(self, source, native_id):
        if self.get(source) != native_id:
            self.save({**self.bindings, source: native_id}, self.backend)

    def unbind(self, source):
        updated = dict(self.bindings)
        updated.pop(source, None)
        self.save(updated, self.backend)
