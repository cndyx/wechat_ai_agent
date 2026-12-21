from __future__ import annotations

import argparse
import asyncio
import logging
import os

from .settings import load
from .sessions import Sessions


class InstanceLock:
    def __init__(self, path):
        self.path = path
        self.file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+b")
        if self.file.tell() == 0:
            self.file.write(b"0"); self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise RuntimeError("This relay state directory is already in use") from None
        return self

    def __exit__(self, *args):
        self.file.close()


def main():
    from . import normalize_no_proxy
    normalize_no_proxy()
    parser = argparse.ArgumentParser(description="Read-only WeChat / WeCom bot / iLink -> Codex / OpenCode")
    parser.add_argument("--config", default="config.wecom.yaml")
    parser.add_argument("action", choices=["check", "run", "briefing"], default="check", nargs="?")
    args = parser.parse_args()
    try:
        settings = load(args.config)
        if args.action != 'briefing':
            from .backend import check_backend
            check_backend(settings)
        if args.action == "check":
            print(f"Configuration valid. Backend: {settings.backend_name}. No WeChat access, model call, or message sent.")
            return 0
        if args.action == 'briefing':
            from .panel_control import PanelControl
            PanelControl(args.config).request_briefing()
            print('Daily briefing requested; the running relay will process it when idle.')
            return 0
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        with InstanceLock(settings.state_dir / "relay.lock"):
            from logging.handlers import RotatingFileHandler
            logger = logging.getLogger("agent_bridge.relay")
            logger.setLevel(logging.INFO)
            logger.propagate = False
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()
            for handler in [logging.StreamHandler(), RotatingFileHandler(
                    settings.state_dir / "relay.log", maxBytes=2_000_000,
                    backupCount=3, encoding="utf-8")]:
                handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
                logger.addHandler(handler)
            from .service import Service
            sessions = Sessions(settings.state_dir / "sessions.json", settings.account)
            asyncio.run(Service(settings, sessions).run())
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        # Provider exceptions can include credentials or message content.
        print(f"Relay stopped: {type(exc).__name__}. Check configuration and local logs.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
