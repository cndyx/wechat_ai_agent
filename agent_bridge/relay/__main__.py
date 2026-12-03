from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path

from .settings import load
from .store import Store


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
    parser = argparse.ArgumentParser(description="Personal WeChat read-only -> Codex -> WeCom group")
    parser.add_argument("--config", default="config.wecom.yaml")
    parser.add_argument("action", choices=["check", "run", "status"], default="check", nargs="?")
    args = parser.parse_args()
    try:
        settings = load(args.config)
        if args.action == "check":
            print("Configuration valid. No WeChat access, model call, or message sent.")
            return 0
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        if args.action == "status":
            # Read-only connection: must not run Store recovery against a live worker.
            import sqlite3
            path = settings.state_dir / "relay.db"
            if not path.exists():
                print("Relay has not started."); return 0
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                print(json.dumps({t: dict(db.execute(f"SELECT status,COUNT(*) FROM {t} GROUP BY status"))
                                  for t in ("inbox", "outbox")}))
            return 0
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
            store = Store(settings.state_dir / "relay.db")
            try:
                asyncio.run(Service(settings, store).run())
            finally:
                store.close()
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        # Provider exceptions can include credentials or message content.
        print(f"Relay stopped: {type(exc).__name__}. Check configuration and local status.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
