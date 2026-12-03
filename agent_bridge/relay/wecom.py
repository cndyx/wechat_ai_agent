from __future__ import annotations

import json
import urllib.error
import urllib.request

from .settings import webhook_url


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
    return parts or ["（无文字结果）"]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class WeComSender:
    """The only network output: validated official group webhook, text payloads."""
    def __init__(self, opener=None):
        self.opener = opener or urllib.request.build_opener(NoRedirect())

    def send(self, env: str, text: str) -> tuple[str, str | None]:
        # Never place the URL, key, server errmsg or exception text into logs.
        try:
            url = webhook_url(env)
        except ValueError:
            return "failed", "webhook_configuration_invalid"
        body = json.dumps({"msgtype": "text", "text": {"content": text}}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with self.opener.open(request, timeout=15) as response:
                result = json.loads(response.read(65536))
        except urllib.error.HTTPError as error:
            if error.code == 429:
                return "retry", "http_rate_limited"
            return ("unknown" if error.code >= 500 else "failed"), f"http_{error.code}"
        except Exception:
            # Timeout/malformed response may follow successful delivery. No blind retry.
            return "unknown", "delivery_unconfirmed"
        if not isinstance(result, dict) or type(result.get("errcode")) is not int:
            return "unknown", "invalid_api_response"
        code = result["errcode"]
        if code == 0:
            return "sent", None
        if code == 45009:
            return "retry", f"wecom_{code}"
        return "failed", f"wecom_{code}"
