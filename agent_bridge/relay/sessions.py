"""Persist only contact-to-Codex bindings, never messages or pending replies."""
import json
from pathlib import Path


class Sessions:
    def __init__(self, path: Path, account: str):
        self.path, self.account = path, account
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
            "account": account, "sessions": {}}
        if data.get("account") != account:
            raise ValueError("Use a separate state directory for each WeChat account")
        self.bindings = data["sessions"]
        if not isinstance(self.bindings, dict) or not all(
                isinstance(k, str) and isinstance(v, str) and v for k, v in self.bindings.items()):
            raise ValueError("Invalid saved sessions")

    def get(self, source):
        return self.bindings.get(source)

    def bind(self, source, native_id):
        if self.get(source) == native_id:
            return
        updated = {**self.bindings, source: native_id}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps({"account": self.account, "sessions": updated},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(self.path)
        self.bindings = updated

    def unbind(self, source):
        updated = dict(self.bindings)
        updated.pop(source, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix('.tmp')
        temp.write_text(json.dumps({'account': self.account, 'sessions': updated},
                                  ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(self.path)
        self.bindings = updated
