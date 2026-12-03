from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml


@dataclass(frozen=True)
class Source:
    conversation: str
    label: str
    webhook_env: str
    prefix: str = ""
    session_id: str | None = None


@dataclass(frozen=True)
class Settings:
    account: str
    state_dir: Path
    working_directory: Path
    sources: tuple[Source, ...]
    model: str | None = None
    instructions: str = "使用简洁中文回答。回复通过企业微信群发送。不要操作微信或发送任何个人微信消息。"
    timeout: float = 600


def webhook_url(env: str) -> str:
    value = os.environ.get(env, "").strip()
    parts = urlsplit(value)
    query = parse_qs(parts.query, keep_blank_values=True)
    if (parts.scheme != "https" or parts.netloc != "qyapi.weixin.qq.com"
            or parts.path != "/cgi-bin/webhook/send" or parts.fragment
            or set(query) != {"key"} or len(query["key"]) != 1 or not query["key"][0]):
        raise ValueError(f"Environment variable {env} must contain a valid WeCom group webhook")
    return value


def load(path: str | Path) -> Settings:
    path = Path(path).resolve()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("personal_wechat_send") is not False:
        raise ValueError("personal_wechat_send must explicitly be false")
    allowed = {"personal_wechat_send", "account", "state_dir", "working_directory", "sources", "model", "instructions", "timeout"}
    if set(raw) - allowed:
        raise ValueError("Unknown relay configuration keys")
    account = str(raw.get("account", "")).strip()
    if not account or account.startswith("REPLACE"):
        raise ValueError("An explicit WeChat account directory is required")
    items = raw.get("sources")
    if not isinstance(items, list) or not items:
        raise ValueError("At least one allowlisted source is required")
    sources = []
    for item in items:
        if not isinstance(item, dict) or set(item) - set(Source.__dataclass_fields__):
            raise ValueError("Invalid source configuration")
        source = Source(**item)
        if not all(isinstance(v, str) and v.strip() for v in (source.conversation, source.label, source.webhook_env)):
            raise ValueError("Source conversation, label and webhook_env are required")
        if not isinstance(source.prefix, str):
            raise ValueError("Source prefix must be a string")
        if len(source.label.encode("utf-8")) > 240 or any(c in source.label for c in "\r\n"):
            raise ValueError("Source label must be a single line of at most 240 UTF-8 bytes")
        if source.session_id is not None and (not isinstance(source.session_id, str) or not source.session_id.strip()):
            raise ValueError("Source session_id must be a nonempty string or null")
        if source.conversation.endswith("@chatroom") and not source.prefix:
            raise ValueError("Group sources require an explicit trigger prefix")
        webhook_url(source.webhook_env)
        sources.append(source)
    if len({s.conversation for s in sources}) != len(sources):
        raise ValueError("Duplicate source conversation")
    cwd = (path.parent / raw.get("working_directory", "agent-workspace")).resolve()
    if not cwd.is_dir():
        raise ValueError("working_directory must exist")
    timeout = float(raw.get("timeout", 600))
    if not 1 <= timeout <= 3600:
        raise ValueError("timeout must be between 1 and 3600 seconds")
    return Settings(account, (path.parent / raw.get("state_dir", "relay-data")).resolve(), cwd,
                    tuple(sources), raw.get("model"), str(raw.get("instructions", Settings.instructions)), timeout)
