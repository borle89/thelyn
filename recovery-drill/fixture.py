"""Synthetic SQLite application used only by the Recovery disaster drill."""
import argparse
import json
from pathlib import Path
import shutil
import signal
import sqlite3

STATE = Path("/state")
HANDOFF = Path("/handoff")
SETTINGS = {"profile": "isolated-fixture", "feature_enabled": True}
ROWS = [(1, "initial"), (2, "committed-while-running")]


def initialize():
    (STATE / "settings.json").write_text(json.dumps(SETTINGS), encoding="utf-8")
    with sqlite3.connect(STATE / "state.db") as db:
        db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, label TEXT NOT NULL)")
        db.execute("INSERT INTO events VALUES (?, ?)", ROWS[0])


def connect_ro(path):
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def check():
    if json.loads((STATE / "settings.json").read_text(encoding="utf-8")) != SETTINGS:
        raise SystemExit("fixture settings mismatch")
    with connect_ro(STATE / "state.db") as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise SystemExit("fixture database quick_check failed")
        if db.execute("SELECT id, label FROM events ORDER BY id").fetchall() != ROWS:
            raise SystemExit("fixture database rows mismatch")


def serve(old):
    if old:
        # Keep the original application connection open so a newly committed
        # row can remain in its WAL while the separate native export runs.
        with sqlite3.connect(STATE / "state.db") as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO events VALUES (?, ?)", ROWS[1])
            db.commit()
            check()
            while True:
                signal.pause()
    else:
        check()
        while True:
            signal.pause()


def export():
    dst = HANDOFF / "source"
    dst.mkdir()
    shutil.copyfile(STATE / "settings.json", dst / "settings.json")
    with connect_ro(STATE / "state.db") as source, sqlite3.connect(dst / "state.db") as result:
        source.backup(result)
        if result.execute("SELECT id, label FROM events ORDER BY id").fetchall() != ROWS:
            raise SystemExit("SQLite native export missed committed rows")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("initialize", "serve-old", "serve-fresh", "export", "check"))
    args = p.parse_args()
    actions = {
        "initialize": initialize,
        "serve-old": lambda: serve(True),
        "serve-fresh": lambda: serve(False),
        "export": export,
        "check": check,
    }
    actions[args.action]()


if __name__ == "__main__":
    main()
