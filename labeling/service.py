"""Persistent Compose service; `open` mints one short-lived invitation for the local Docker user."""

import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

from importers.simplefin.wealthfolio_client import COMPOSE_URL

TICKETS = Path("/run/finance-review")
TICKET_SECONDS = 60
SESSION_SECONDS = 12 * 60 * 60


def issue(directory):
    now = time.time()
    for path in directory.glob("launch-*"):
        try:
            if now - path.stat().st_mtime >= TICKET_SECONDS:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
    ticket = secrets.token_urlsafe(32)
    with (directory / ("launch-" + ticket)).open("x"):
        pass
    return ticket


class Sessions:
    def __init__(self, directory):
        self.directory = directory
        self.expires = {}

    def exchange(self, ticket):
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
            return None
        path = self.directory / ("launch-" + ticket)
        try:
            age = time.time() - path.stat().st_mtime
            path.unlink()  # only one exchange can consume it
        except FileNotFoundError:
            return None
        if not 0 <= age < TICKET_SECONDS:
            return None
        now = time.monotonic()
        self.expires = {k: v for k, v in self.expires.items() if v > now}
        key = secrets.token_urlsafe(32)
        self.expires[key] = now + SESSION_SECONDS
        return key

    def accepts(self, key):
        return self.expires.get(key, 0) > time.monotonic()


def main(argv):
    port = int(os.environ.get("REVIEW_PORT", "8089"))
    if argv == ["open"]:
        print(f"http://127.0.0.1:{port}/#open={issue(TICKETS)}")
        return
    root = Path(os.environ["FINANCE_DATA"])
    if argv == ["check"]:
        from labeling.workspace import check_inputs
        labels = root / "labels"
        check_inputs(root, json.loads((labels / "config.json").read_text(encoding="utf-8")))
        if not all(os.access(root / "simplefin" / name, os.R_OK) for name in ("local-last-sync.json", "account-map.json")):
            raise SystemExit("Review cannot read the last actual import or private account map.")
        if (not all(os.access(p, os.W_OK | os.X_OK) for p in (labels, root / "maintenance"))
                or ((labels / "ledger.jsonl").exists() and not os.access(labels / "ledger.jsonl", os.W_OK))):
            raise SystemExit("The review user needs write access to the private labels, ledger and lock directory.")
        return
    if argv:
        raise SystemExit("usage: python -m labeling.service [open|check]")
    from labeling.serve import serve
    serve(root, COMPOSE_URL, port, sessions=Sessions(TICKETS))


if __name__ == "__main__":
    main(sys.argv[1:])
