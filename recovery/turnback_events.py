"""Write redacted Turnback event receipts without depending on the Commander service."""
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import time

ENV = "HOMELAB_COMMANDER_TURNBACK_WEBHOOK_RECEIPTS"
WATCHDOG_ENV = "HOMELAB_COMMANDER_TURNBACK_WATCHDOG_STATE"
ALLOWED = {"turnback.backup_succeeded","turnback.backup_failed","turnback.recovery_activated",
           "turnback.recovery_succeeded","turnback.recovery_failed","platform.incident","platform.resolved"}


def record(kind, data, key, *, directory=None, occurred=None):
    """Atomic per-transition receipt; no request payload, URL, key, or passphrase."""
    if kind not in ALLOWED:
        raise ValueError("Invalid Turnback event")
    directory = directory if directory is not None else os.environ.get(ENV)
    if not directory:
        return False
    folder = Path(directory)
    identity = hashlib.sha256(json.dumps([kind,key],sort_keys=True).encode()).hexdigest()
    path = folder / (identity + ".json")
    temporary = None
    try:
        if path.exists():
            return True
        fd,temporary = tempfile.mkstemp(prefix=".turnback-event-",dir=folder)
        with os.fdopen(fd,"w") as stream:
            json.dump({"id":identity,"kind":kind,"occurred":time.time() if occurred is None else occurred,"data":data},stream,sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary,path)
        return True
    except OSError:
        logging.getLogger(__name__).warning("Turnback event receipt unavailable")
        return False
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)
