"""Seed standard CE webhook files in the existing shared state directory.

Only the installer-selected default location is used. Explicit operator paths
are never replaced, and empty configurations do not activate any destinations.
"""
import json
import os
from pathlib import Path
import tempfile

from . import webhooks, webhook_out, platform_webhooks

DEFAULT_STATE_ENV = "HOMELAB_COMMANDER_WEBHOOK_DEFAULT_STATE_DIR"


def _seed(path, value):
    if path.exists() or path.is_symlink():
        return
    fd, scratch = tempfile.mkstemp(prefix=".webhook-default-",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as file:
            json.dump(value,file)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        # Publish only a fully written file, and never replace concurrent
        # installer/WEB/worker creation or an existing operator configuration.
        try:
            os.link(scratch,path)
        except FileExistsError:
            pass
    finally:
        os.unlink(scratch)


def configure(environ):
    raw = environ.get(DEFAULT_STATE_ENV)
    if not raw:
        return
    directory = Path(raw)
    if not directory.is_absolute():
        raise ValueError("Webhook default state must be absolute")
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if not environ.get(webhooks.CONFIG):
        inbound = directory / "incoming.json"
        _seed(inbound,{"inbox":str(directory / "inbox.sqlite3"),"routes":{}})
        environ[webhooks.CONFIG] = str(inbound)
    if not environ.get(webhook_out.ENV):
        outbound = directory / "outgoing.json"
        _seed(outbound,{"destinations":{}})
        environ[webhook_out.ENV] = str(outbound)
        if not environ.get(platform_webhooks.STATE_ENV):
            environ[platform_webhooks.STATE_ENV] = str(directory / "outbox.sqlite3")


def main(argv=None):
    """Run the existing standalone delivery worker with standard empty defaults."""
    configure(os.environ)
    return platform_webhooks.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
