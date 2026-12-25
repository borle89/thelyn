"""Read-only collector for Turnback lifecycle receipts on either independent host."""
import json
from pathlib import Path
import re

ENV = "HOMELAB_COMMANDER_TURNBACK_WEBHOOK_RECEIPTS"
_ID = re.compile(r"[a-f0-9]{64}")


def collect(box,directory):
    from .platform_webhooks import HISTORY_DAYS
    directory=Path(directory)
    if not directory.is_dir():
        raise ValueError("Turnback receipt directory unavailable")
    receipts=[]
    for path in sorted(directory.glob("*.json")):
        if not _ID.fullmatch(path.stem):
            continue
        receipt=json.loads(path.read_text())
        if receipt["id"] != path.stem or not (receipt["kind"].startswith("turnback.") or receipt["kind"] in {"platform.incident","platform.resolved"}):
            raise ValueError("Invalid Turnback receipt")
        if receipt["occurred"] < box.clock() - HISTORY_DAYS*86400:
            continue
        receipts.append(receipt)
    for receipt in sorted(receipts,key=lambda row:(row["occurred"],row["kind"]=="platform.resolved",row["id"])):
        box.publish(receipt["kind"],receipt["data"],dedup_key=["turnback",receipt["id"]],occurred=receipt["occurred"])
