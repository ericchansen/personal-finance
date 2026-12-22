"""A disposable Compose project with synthetic data. Never start the sync worker."""

import base64
import json
import os
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from importers.simplefin.wealthfolio_client import COMPOSE_URL, WealthfolioClient
from labeling.__main__ import setup
from labeling.service import SESSION_SECONDS, TICKET_SECONDS, Sessions, issue
from labeling.workspace import Workspace

ROOT = Path(__file__).resolve().parents[1]


def test_local_invitations_and_sessions_expire_and_do_not_survive_restart(tmp_path, monkeypatch):
    session = Sessions(tmp_path)
    ticket = issue(tmp_path)
    old = time.time() - TICKET_SECONDS - 1
    os.utime(tmp_path / ("launch-" + ticket), (old, old))
    assert session.exchange(ticket) is None
    fresh = issue(tmp_path)
    os.utime(tmp_path / ("launch-" + fresh), (time.time() - 1,) * 2)
    key = session.exchange(fresh)
    assert key != fresh and session.exchange(fresh) is None and session.accepts(key)
    assert not Sessions(tmp_path).accepts(key)
    monkeypatch.setattr("labeling.service.time.monotonic", lambda: session.expires[key] + SESSION_SECONDS)
    assert not session.accepts(key)


def test_only_the_service_can_select_the_fixed_compose_peer():
    with pytest.raises(ValueError):
        WealthfolioClient(COMPOSE_URL)
    with pytest.raises(ValueError):
        WealthfolioClient("http://other-service:8088", compose=True)
    assert WealthfolioClient(COMPOSE_URL, compose=True).origin == "http://127.0.0.1:8088"


@pytest.mark.skipif(not os.environ.get("WEALTHFOLIO_IT"), reason="set WEALTHFOLIO_IT=1")
def test_persistent_review_compose_offline_auth_restart_lock_and_undo(tmp_path):
    hasher = pytest.importorskip("argon2").PasswordHasher()
    project = "review-it-" + uuid.uuid4().hex[:12]
    root = tmp_path / "synthetic"
    for folder in ("simplefin", "raw/simplefin", "labels", "maintenance", "wealthfolio"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    config = root / "labels" / "config.json"
    config.write_text(json.dumps({"spenders": {"a": "Ann", "b": "Ben", "j": "Joint"}, "needWant": {}}))
    (root / "simplefin" / "account-map.json").write_text('{"version":1,"accounts":{}}')
    (root / "simplefin" / "local-last-sync.json").write_text('{"errors":[],"accounts":[],"warnings":[]}')
    # Both application images run as non-root users, not necessarily the Linux pytest runner.
    # These directories live inside this test's private temporary root, never the deployed data tree.
    for n in ("labels", "maintenance", "wealthfolio"):
        (root / n).chmod(0o1777)
    with socket.socket() as a, socket.socket() as b:
        a.bind(("127.0.0.1", 0))
        b.bind(("127.0.0.1", 0))
        wf_port, port = a.getsockname()[1], b.getsockname()[1]
    url, native = f"http://127.0.0.1:{port}", f"http://127.0.0.1:{wf_port}"
    password = secrets.token_urlsafe(24)
    env = {**os.environ, "FINANCE_DATA": str(root), "TZ": "UTC", "SYNC_AT": "06:00", "WF_BIND_ADDR": "127.0.0.1",
           "WF_PORT": str(wf_port), "REVIEW_PORT": str(port), "FINANCE_APP_IMAGE": project + ":test",
           "WF_CORS_ALLOW_ORIGINS": native + ",http://127.0.0.1:8088", "WEALTHFOLIO_PASSWORD": password,
           "WF_SECRET_KEY": base64.b64encode(secrets.token_bytes(32)).decode(), "WF_AUTH_PASSWORD_HASH": hasher.hash(password)}
    env.pop("WF_IMAGE", None)
    override = tmp_path / "compose.test.json"
    override.write_text(json.dumps({"services": {s: {"container_name": project + "-" + s} for s in ("review", "wealthfolio")}}))

    def dc(*args):
        result = subprocess.run(["docker", "compose", "-p", project, "-f", str(ROOT / "compose.yml"),
                                 "-f", str(override), *args], env=env, capture_output=True, text=True)
        if result.returncode:
            pytest.fail(f"synthetic compose {args[0]} failed: {result.stderr[-2000:]}")
        return result.stdout.strip()

    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def req(path, key=None, body=None, headers=None):
        h = {"Origin": url, "Content-Type": "application/json", **(headers or {})}
        if key:
            h["Authorization"] = "Bearer " + key
        data = None if body is None else json.dumps(body).encode()
        with op.open(urllib.request.Request(url + path, data=data, headers=h), timeout=30) as resp:
            return json.load(resp) if "json" in resp.headers.get("Content-Type", "") else resp.read()

    def denied(path, key=None, body=None, headers=None):
        with pytest.raises(urllib.error.HTTPError) as err:
            req(path, key, body, headers)
        assert err.value.code == 403

    def invitation():
        invitation = dc("exec", "-T", "review", "python", "-m", "labeling.service", "open")
        assert invitation.startswith(url + "/#open=")
        return invitation

    def launch():
        ticket = invitation().partition("#open=")[2]
        key = req("/api/unlock", ticket, {})["token"]
        denied("/api/unlock", ticket, {})
        return key

    try:
        dc("up", "--build", "--no-deps", "-d", "--wait", "review")
        assert dc("ps", "--services") == "review"
        assert dc("port", "review", str(port)) == f"127.0.0.1:{port}"
        dc("exec", "-T", "review", "python", "-m", "labeling.service", "check")
        assert req("/healthz") == {"ready": True}
        denied("/api/monitor")
        key = launch()
        status = req("/api/monitor", key)
        assert not status["online"] and status["lastRun"]
        dc("up", "--no-deps", "-d", "--wait", "wealthfolio")
        client = WealthfolioClient(native)
        client.login(password)
        client.put("/settings", {"baseCurrency": "USD", "timezone": "UTC", "onboardingCompleted": True})
        account = client.post("/accounts", {"name": "Synthetic Review Card", "accountType": "CREDIT_CARD", "currency": "USD",
                              "isActive": True, "isDefault": False, "trackingMode": "TRANSACTIONS"})
        day = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        created = client.save_activities(creates=[{"accountId": account["id"], "activityType": "WITHDRAWAL", "currency": "USD",
                                                   "activityDate": day, "amount": "7", "comment": "Synthetic Corner Shop"}])
        assert not created["errors"]
        client.put("/spending/settings", {"enabled": True, "accountIds": [account["id"]]})
        setup(Workspace(root, client, "test"))
        row, = req("/api/quick", key)["rows"]
        assert row["account"]["name"] == "Synthetic Review Card"
        assert req("/api/monitor", key)["online"] and b"Spender labeler" in req("/labeler")
        denied("/api/quick", key, headers={"Host": "invalid.example"})
        choice = {"id": row["id"], "choices": {"spender": "Joint"}, "state": row["state"], "action": uuid.uuid4().hex}
        denied("/api/quick", key, choice, {"Origin": "http://invalid.example"})
        lock = root / "maintenance" / "wealthfolio-write.lock"
        lock.write_text('{"host":"synthetic-other-writer","pid":123}')
        with pytest.raises(urllib.error.HTTPError) as err:
            req("/api/quick", key, choice)
        assert err.value.code == 423 and lock.is_file()
        lock.unlink()
        action = req("/api/quick", key, choice)
        assert req("/api/quick", key)["rows"][0]["spender"] == "Joint" and not lock.exists()
        assert req("/api/quick/undo", key, action)["undone"] == 1
        assert req("/api/quick", key)["rows"][0]["spender"] is None
        identity = dc("ps", "-q", "review")
        # Optional local browser acceptance, in this synthetic project only.
        if browser_path := os.environ.get("REVIEW_TEST_BROWSER"):
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser = (pw.firefox.launch(headless=True) if browser_path == "firefox" else
                           pw.chromium.launch(executable_path=browser_path, headless=True))
                for _ in range(2):
                    page = browser.new_page()
                    page.goto(invitation())
                    page.get_by_text("Online · Last update", exact=False).wait_for()
                    page.get_by_role("button", name="Review purchases").click()
                    page.locator("#purchase").get_by_text("Synthetic Review Card", exact=False).wait_for()
                    assert not page.evaluate("location.hash")
                    if _ == 0:
                        # Reproduce a previously confirmed spender with a missing category.
                        page.get_by_role("button", name="Ben", exact=True).click()
                        page.get_by_role("button", name="Save & next").click()
                        page.get_by_text("Batch complete", exact=True).wait_for()
                        page.reload()
                        page.get_by_role("button", name="Review purchases").click()
                        page.locator("#people strong").get_by_text("Ben").wait_for()
                        category = page.get_by_label("Category", exact=True)
                        category.focus()
                        category.press("Home")
                        category.press("ArrowDown")
                        category.press("Enter")
                        assert category.input_value()
                        page.get_by_role("button", name="Save & next").click()
                        page.get_by_text("Batch complete", exact=True).wait_for()
                        native_row = client.get("/spending/cash-activities")[0]
                        assert native_row["eventId"] and native_row["assignments"]
                        page.get_by_role("button", name="Undo", exact=True).click()
                        page.get_by_label("Category", exact=True).wait_for()
                        restored = client.get("/spending/cash-activities")[0]
                        assert restored["eventId"] == native_row["eventId"] and not restored["assignments"]
                    page.get_by_role("link", name="Full spending labeler").click()
                    page.get_by_role("button", name="Check set").wait_for()
                    page.close()
                browser.close()
        assert req("/api/config", launch())["spenders"]["j"] == "Joint"  # second tab, same service
        dc("restart", "review")
        dc("up", "--no-deps", "--no-build", "-d", "--wait", "review")
        assert dc("ps", "-q", "review") == identity
        denied("/api/monitor", key)
        second = launch()
        assert req("/api/monitor", second)["online"]
        req("/api/config", second)
        dc("stop", "wealthfolio")
        before = (root / "labels" / "ledger.jsonl").read_bytes()
        assert not req("/api/monitor", second)["online"] and req("/healthz")["ready"]
        with pytest.raises(urllib.error.HTTPError) as err:
            req("/api/quick", second, choice)
        assert err.value.code == 503 and (root / "labels" / "ledger.jsonl").read_bytes() == before
    finally:
        dc("--profile", "review", "down", "--volumes")
        subprocess.run(["docker", "image", "rm", project + ":test"], capture_output=True)
