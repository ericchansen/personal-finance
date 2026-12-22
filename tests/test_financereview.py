"""Synthetic private monitor and review inputs. No request goes to a real finance service."""

import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
import uuid

import pytest

from labeling import monitor, quick, reviewcontext
from labeling.features import raw_index
from labeling.serve import Labeler, make_server
from labeling.service import Sessions, issue
from test_labeling import world  # noqa: F401


def saved(root, when, **overrides):
    p = root / "simplefin" / "local-last-sync.json"
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps({"errors": [], "warnings": [], "accounts": [], **overrides}), encoding="utf-8")
    os.utime(p, (when.timestamp(), when.timestamp()))
    return p


def test_monitor_uses_actual_run_and_separates_legacy_errors(tmp_path):
    now = datetime(2026, 6, 10, 12, tzinfo=timezone.utc)
    (tmp_path / "compose.env").write_text("TZ=America/Chicago\nSYNC_AT=06:00\n")
    note = "Connection to Synthetic Bank may need attention. Auth Required"
    f = saved(
        tmp_path,
        now - timedelta(days=1),
        errors=[note, "Wealthfolio values did not settle to source balances: Synthetic Card", "Unknown input"],
        warnings=["Synthetic Cash: balance is dated 2026-06-02"],
        accounts=[{"name": "Native name for synthetic cash", "balanceDate": "2026-06-02"}],
    )
    (f.parent / "local-preview.json").write_text('{"errors":[],"accounts":[],"warnings":[]}')
    (f.parent / "local-sync-crashed").touch()
    (tmp_path / "labels").mkdir()
    (tmp_path / "labels/config.json").write_text("{}")
    (tmp_path / "labels/apply-pending").touch()
    v = monitor.status(tmp_path, now)
    assert v["ageMinutes"] == 1440 and v["schedule"] == "Daily update missed"
    issues = {k: info for k, *info in v["issues"]}
    assert set(issues) == {
        "Institution sign-in",
        "Balance discrepancy",
        "Import error",
        "Import failed",
        "Stale balances",
        "Label pass incomplete",
    }
    assert issues["Stale balances"][1] == ["Synthetic Cash · 2026-06-02"]
    assert issues["Import error"][1] == ["Unknown input"] and "nonblocking" in issues["Institution sign-in"][0]


def test_monitor_grace_late_and_unreadable_runs(tmp_path):
    now = datetime(2026, 6, 12, 6, 5, tzinfo=timezone.utc)
    assert monitor.status(tmp_path, now)["lastRun"] is None
    f = saved(tmp_path, now - timedelta(days=1))
    assert monitor.status(tmp_path, now)["schedule"] == "Daily update due"
    saved(tmp_path, now + timedelta(minutes=21))
    assert monitor.status(tmp_path, now + timedelta(minutes=30))["schedule"] == "Daily update completed late"
    f.write_text('{"errors":[]}')
    assert monitor.status(tmp_path, now)["issues"][0][0] == "Report incomplete"


def make_recent(world):
    fake, ws = world
    today = datetime.now(ws.zone).date().isoformat()
    for i in range(7):
        fake.add(
            f"quick-{i}",
            "card",
            f"Sample Corner Shop {i}",
            amount=7 + i,
            day=today,
            visibleSpendingAmount=7 + i,
            currency="USD",
            updatedAt=f"{today}T00:00:00Z",
        )
    ws.refresh()
    return fake, ws


def test_open_and_skip_never_write_and_undo_restores_only_selected_row(world):
    fake, ws = make_recent(world)
    app = Labeler(ws)
    get = lambda skip="": app.handle("GET", "/api/quick", {"skip": skip}, {})["rows"]
    first = get()
    assert len(first) == 5
    r = first[0]
    assert r["id"] not in {x["id"] for x in get(r["id"])}
    assert fake.backups == 0 and not ws.ledger.entries

    def save(row, field, value):
        return app.handle(
            "POST", "/api/quick", {}, {"id": row["id"], "state": row["state"], "field": field, "value": value}
        )

    action = save(r, "spender", "Joint")
    assert fake.rows[r["id"]]["eventId"] == "event-Joint" and not fake.rows["ann-0"]["eventId"]
    with pytest.raises(ValueError, match="changed"):
        save(r, "spender", "Ben")
    assert app.handle("POST", "/api/quick/undo", {}, action) == {"undone": 1}
    assert fake.rows[r["id"]]["eventId"] is None
    action = save(get()[0], "category", "cat_groceries")
    assert fake.rows[r["id"]]["assignments"][0]["categoryId"] == "cat_groceries"
    app.handle("POST", "/api/quick/undo", {}, action)
    assert not fake.rows[r["id"]]["assignments"] and fake.backups == 1


def test_blind_rows_and_explicit_clears_are_not_suggested_or_replaced(world):
    fake, ws = make_recent(world)
    ws.label(None, ids=["quick-0"])
    ws.config["checkAccounts"] = ["acct-card"]
    held = ws.check_ids()
    rows = quick.view(ws)["rows"]
    assert not {r["id"] for r in rows}.intersection(held)
    with pytest.raises(ValueError):
        quick.change(
            ws, {"id": "quick-0", "state": quick.state(ws, "quick-0"), "field": "spender", "value": "Ann"}
        )


def test_hint_requires_current_target_and_still_valid_prior_household_decision(world):
    fake, ws = make_recent(world)
    ws.by = "labeling serve"
    day = (datetime.now(ws.zone).date() - timedelta(days=3)).isoformat()
    fake.add("prior", "card", "Sample Corner prior", amount=6, day=day, visibleSpendingAmount=6, currency="USD")
    ws.refresh()
    ws.label("Ann", ids=["prior"])
    i = "quick-6"
    suggestion = {
        "activityId": i,
        "beneficiary": "Ann",
        "date": ws.rows[i]["activityDate"][:10],
        "merchant": ws.display[i],
        "evidence": [{"activityId": "prior", "scope": "purchase", "matches": ["merchant"]}],
    }
    path = ws.dir / "beneficiary-suggestions.json"
    path.write_text(json.dumps({"suggestions": [suggestion]}))
    assert quick.saved_hints(ws, [i]) == {i: "Ann"}
    ws.rows[i]["updatedAt"] = "2099-01-01T00:00:00Z"
    assert not quick.saved_hints(ws, [i])
    ws.rows[i]["updatedAt"] = f"{day}T00:00:00Z"
    ws.label("Joint", ids=["prior"])
    assert not quick.saved_hints(ws, [i])


def context_world(world):
    fake, ws = make_recent(world)
    sample_accounts = [
        {"id": "acct-card", "name": "Everyday Rewards Visa 6782", "accountType": "CREDIT_CARD"},
        {"id": "acct-checking", "name": "Household Checking 1234", "accountType": "CASH"},
    ]
    accounts = {a["id"]: a for a in (*fake.list_accounts(), *sample_accounts)}
    fake.list_accounts = lambda: list(accounts.values())
    sources = []
    entries = {}
    for i, dest, org, source_name, description, payee, memo in [
        ("quick-6", "acct-card", "Juniper Bank", "Rewards Visa (6782)", "LANTERN BOOKS POS",
         "Lantern Books", "West counter"),
        ("quick-5", "acct-checking", "Fieldstone Credit Union", "Checking (1234)", "ELECTRONIC PMT CARD SERVICES",
         "Card services", "Scheduled payment"),
    ]:
        src, tid = f"synthetic-source-{i}", f"synthetic-transaction-{i}"
        txn = {"id": tid, "description": description, "payee": payee, "memo": memo}
        sources.append({"id": src, "name": source_name, "org": {"name": org}, "transactions": [txn]})
        entries[src] = {"wealthfolioAccountId": dest}
        fake.rows[i].update(accountId=dest, idempotencyKey=f"simplefin:{src}:{tid}", notes=description)
    snap = ws.data_dir / "raw" / "simplefin" / "2026-03-01"
    snap.mkdir(parents=True)
    (snap / "synthetic.json").write_text(json.dumps({"accounts": sources}))
    entry_file = ws.data_dir / "simplefin" / "account-map.json"
    entry_file.parent.mkdir(exist_ok=True)
    entry_file.write_text(json.dumps({"version": 1, "accounts": entries}))
    ws.raw, ws.source_accounts = raw_index(ws.data_dir)
    ws.refresh()
    return fake, ws


def test_context_follows_row_through_skip_and_undo_and_never_guesses_paid_card(world):
    fake, ws = context_world(world)
    app = Labeler(ws)
    get = lambda skip="": app.handle("GET", "/api/quick", {"skip": skip}, {})["rows"][0]
    charge = get()
    assert charge["account"] == {"name": "Everyday Rewards Visa", "type": "Credit card", "ending": "6782",
                                 "institution": "Juniper Bank"}
    assert charge["kind"] == "Card charge" and charge["details"] == [["Statement", "LANTERN BOOKS POS"], ["Memo", "West counter"]]
    payment = get(charge["id"])
    assert payment["account"] == {"name": "Household Checking", "type": "Cash account", "ending": "1234",
                                  "institution": "Fieldstone Credit Union"}
    assert payment["unlinkedPayment"] and payment["counterpart"] is None
    change = app.handle("POST", "/api/quick", {}, {"id": charge["id"], "field": "spender", "value": "Ann", "state": charge["state"]})
    assert get()["spenderBy"] == "Household decision"
    app.handle("POST", "/api/quick/undo", {}, change)
    restored = get()
    assert restored["account"] == charge["account"] and restored["spender"] is None
    ws.config["accounts"]["acct-card"] = {"default": "Ann"}
    ws.sync([charge["id"]])
    assert quick.view(ws)["rows"][0]["spenderBy"] == "Account default · not confirmed"
    assert fake.rows[charge["id"]]["eventId"] == "event-Ann"


def test_missing_or_conflicting_context_is_not_inferred_and_numbers_are_not_returned(world):
    _, ws = context_world(world)
    r = ws.rows["quick-6"]
    m = reviewcontext.sources(ws.data_dir)
    raw = ws.raw[r["idempotencyKey"]]
    full = "6782" * 4
    raw.update(payee=r["accountId"], description=f"Shop {full} {raw['id']}", memo="Reference: ZX9-7654; " + "-".join(["6782"] * 4))
    r["notes"] = full
    ws.display["quick-6"] = full
    ws.accounts[r["accountId"]].update(accountNumber=full, name=f"Rewards {full}")
    view = quick.view(ws)["rows"][0]
    text = json.dumps(view)
    assert full not in text and "-".join(["6782"] * 4) not in text and "ZX9-7654" not in text
    assert all(v not in text for v in (r["accountId"], r["idempotencyKey"], raw["id"], raw["sourceAccount"]))
    assert view["account"]["ending"] == "6782"
    ws.accounts[r["accountId"]]["accountNumber"] = "9999"
    assert reviewcontext.describe(ws, "quick-6", m, {})["account"]["ending"] is None
    ws.accounts.pop(r["accountId"])
    r["idempotencyKey"] = None
    sparse = reviewcontext.describe(ws, "quick-6", {r["accountId"]: ["ambiguous-a", "ambiguous-b"]}, {})
    assert sparse["account"] == {"name": "", "type": None, "institution": "", "ending": None}


def test_only_opposite_posted_native_transfer_legs_are_counterparts(world):
    fake, ws = context_world(world)
    for i, direction in (("quick-5", "TRANSFER_OUT"), ("quick-6", "TRANSFER_IN")):
        fake.rows[i].update(sourceGroupId="test-pair", activityType=direction, status="POSTED")
    ws.refresh()
    pairs = reviewcontext.counterparts(ws, ["quick-5"])
    evidence = reviewcontext.describe(ws, "quick-5", reviewcontext.sources(ws.data_dir), pairs)
    assert evidence["counterpart"]["institution"] == "Juniper Bank" and not evidence["unlinkedPayment"]
    fake.rows["quick-4"].update(sourceGroupId="test-pair", activityType="TRANSFER_IN", status="POSTED")
    assert not reviewcontext.counterparts(ws, ["quick-5"])
    ws.rows["quick-6"].update(activityType="CREDIT")
    raw = ws.raw[ws.rows["quick-6"]["idempotencyKey"]]
    assert reviewcontext.describe(ws, "quick-6", {}, {})["kind"] == "Credit"
    raw["description"] = "Refund for returned purchase"
    assert reviewcontext.describe(ws, "quick-6", {}, {})["kind"] == "Refund"


def test_offline_monitor_works_without_loading_workspace_or_exposing_private_status(tmp_path, monkeypatch):
    saved(tmp_path, datetime.now(timezone.utc), errors=["synthetic issue"])
    monkeypatch.setattr(
        "labeling.serve.WealthfolioClient.get", lambda *a: (_ for _ in ()).throw(ConnectionRefusedError())
    )
    monkeypatch.setattr(
        "labeling.serve.connect", lambda *a: pytest.fail("monitor cannot require Wealthfolio login")
    )
    sessions = Sessions(tmp_path)
    ticket = issue(tmp_path)
    # NTFS timestamps may round a fraction of a microsecond ahead of Python's float clock.
    os.utime(tmp_path / ("launch-" + ticket), (time.time() - 1,) * 2)
    key = sessions.exchange(ticket)
    with make_server(data_dir=tmp_path, sessions=sessions) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/api/monitor"
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(url)
            assert err.value.code == 403
            with urllib.request.urlopen(
                urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
            ) as resp:
                status = json.load(resp)
            assert not status["online"] and status["lastRun"] and status["issues"][0][0] == "Import error"
        finally:
            server.shutdown()
            thread.join()


def test_one_review_action_for_both_fields_is_idempotent_and_undoable(world):
    fake, ws = make_recent(world)
    app = Labeler(ws)
    r = quick.view(ws)["rows"][0]
    body = {"action": uuid.uuid4().hex, "id": r["id"], "state": r["state"],
            "choices": {"spender": "Ben", "category": "cat_groceries"}}
    saved = app.handle("POST", "/api/quick", {}, body)
    assert saved["saved"] == ["spender", "category"] and not saved["partial"]
    assert app.handle("POST", "/api/quick", {}, body) == saved
    assert len([e for e in ws.ledger.entries if e.get("action") == saved["action"]]) == 2
    assert fake.rows[r["id"]]["eventId"] == "event-Ben"
    assert app.handle("POST", "/api/quick/undo", {}, saved) == {"undone": 2}
    assert not fake.rows[r["id"]]["eventId"] and not fake.rows[r["id"]]["assignments"]
    with pytest.raises(quick.Changed):
        app.handle("POST", "/api/quick", {}, body)


def test_failed_second_field_reports_confirmed_leg_without_reapplying_it(world, monkeypatch):
    fake, ws = make_recent(world)
    r = quick.view(ws)["rows"][0]
    send = fake.put
    def fail(path, body):
        if path.endswith("/assignments"):
            raise OSError("synthetic timeout")
        return send(path, body)
    monkeypatch.setattr(fake, "put", fail)
    app = Labeler(ws)
    body = {"id": r["id"], "state": r["state"], "action": uuid.uuid4().hex,
            "choices": {"category": "cat_food", "spender": "Ben"}}
    saved = app.handle("POST", "/api/quick", {}, body)
    assert saved["partial"] and saved["saved"] == ["spender"]
    assert app.handle("POST", "/api/quick", {}, body) == saved
    assert app.handle("POST", "/api/quick/undo", {}, saved) == {"undone": 1}
    assert not fake.rows[r["id"]]["eventId"] and not fake.rows[r["id"]]["assignments"]


def test_quick_workspace_reads_bounded_window_and_never_trains(world, monkeypatch):
    fake, full = make_recent(world)
    calls = []
    get = fake.get
    def record(path):
        calls.append(path)
        return get(path)
    monkeypatch.setattr(fake, "get", record)
    monkeypatch.setattr(full.__class__, "train", lambda self: pytest.fail("No model needed for quick review"))
    ws = quick.QuickWorkspace(full.data_dir, fake, full.by)
    rows = quick.view(ws)["rows"]
    assert len(rows) == 5
    assert "/spending/cash-activities" not in calls
    assert sum("startDate=" in path for path in calls) == 1
    assert "/spending/budget" not in calls


def test_quick_blind_guard_agrees_with_full_history_for_recent_shared_purchases(world):
    fake, ws = make_recent(world)
    config = ws.dir / "config.json"
    config.write_text(json.dumps({**ws.config, "checkAccounts": ["acct-card"], "checkSize": 4}))
    for n in range(50):
        fake.add(f"past-{n}", "card", "Synthetic past", day="2021-01-01", visibleSpendingAmount=9)
    ws.load()
    fast = quick.QuickWorkspace(ws.data_dir, fake, ws.by)
    eligible = sorted(quick.recent(ws), key=lambda i: (ws.rows[i]["activityDate"], i), reverse=True)
    for skip in ([], eligible[:2]):
        got = [r["id"] for r in quick.view(fast, skip)["rows"]]
        assert got == [i for i in eligible if i not in skip][:5]
        assert not set(ws.check_ids()).intersection(got)


@pytest.mark.skipif(not os.environ.get("REVIEW_TEST_BROWSER"), reason="optional hosted browser acceptance")
def test_editable_review_in_browser_with_large_history(world, monkeypatch):
    from playwright.sync_api import sync_playwright
    fake, ws = context_world(world)
    # The same invented history, rules and purchase as the before capture.
    for n in range(10000):
        fake.add(f"past-{n}", "ann" if n % 2 else "ben", f"Historic {n % 149}", day="2025-01-10",
                 currency="USD", visibleSpendingAmount=9)
    for n in range(500):
        fake.rules.append({"id": f"old-{n}", "categoryId": "cat_groceries", "isGlobal": True,
                           "matchType": "exact", "pattern": f"Other merchant {n}"})
    now = datetime.now(timezone.utc)
    saved(ws.data_dir, now, accounts=[{"name": "Sample card", "balanceDate": (now.date()-timedelta(days=5)).isoformat()}],
          warnings=["Connection to Synthetic Bank may need attention. Auth Required"],
          errors=["Wealthfolio values did not settle to source balances: Synthetic card"])
    (ws.dir / "model.json").touch()
    monkeypatch.setattr("labeling.serve.WealthfolioClient.get", lambda *a: {})
    gate = threading.Event()
    gate.set()
    send = fake.put
    def slow_put(path, body):
        assert gate.wait(10)
        return send(path, body)
    monkeypatch.setattr(fake, "put", slow_put)
    with make_server(ws) as srv, sync_playwright() as pw:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        engine = os.environ["REVIEW_TEST_BROWSER"]
        browser = pw.firefox.launch() if engine == "firefox" else pw.chromium.launch(executable_path=engine)
        try:
            page = browser.new_page(viewport={"width":900, "height":780}, color_scheme="dark")
            writes, errors = [], []
            page.on("request", lambda q: writes.append(q.url) if q.method == "POST" else None)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{srv.server_port}/")
            t = time.perf_counter()
            page.locator("#start").click()
            page.locator("#purchase h3:visible").wait_for()
            print("synthetic hosted click-to-card ms:", round(1000*(time.perf_counter()-t)))
            ben = page.get_by_role("button", name="Ben", exact=True)
            ms = ben.evaluate("""b=>{const start=performance.now();b.click();if(b.getAttribute('aria-pressed')!=='true'||
                document.querySelector('#category').disabled)throw Error('Selection blocked');return performance.now()-start}""")
            assert ms < 100 and not writes
            print("synthetic local selection to enabled category ms:", ms)
            capture = os.environ.get("SYNTHETIC_REVIEW_CAPTURES")
            if capture:
                page.screenshot(path=Path(capture) / "finance-review-synthetic.png")
            page.set_viewport_size({"width":375,"height":760})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if capture:
                page.screenshot(path=Path(capture) / "finance-review-mobile-synthetic.png", full_page=True)
            page.get_by_role("button", name="Ann", exact=True).click()
            assert ben.get_attribute("aria-pressed") == "false"
            page.get_by_label("Category", exact=True).select_option("cat_groceries")
            page.get_by_role("button", name="Skip for now").click()
            page.get_by_text("2 of 5", exact=True).wait_for()
            assert not writes and page.locator("#category").input_value() == ""
            assert not page.get_by_text("Skipped. Nothing was saved.").count()
            page.locator("#category").select_option("cat_food_coffee")
            ben.click()
            gate.clear()
            page.get_by_role("button", name="Save & next").click()
            page.get_by_role("button", name="Saving…").wait_for()
            page.locator("#decision").evaluate("f=>f.requestSubmit()")
            assert len(writes) == 1
            gate.set()
            page.get_by_text("3 of 5", exact=True).wait_for()
            assert fake.rows["quick-5"]["eventId"] == "event-Ben"
            assert fake.rows["quick-5"]["assignments"][0]["categoryId"] == "cat_food_coffee"
            page.get_by_role("button", name="Undo", exact=True).click()
            page.get_by_text("2 of 5", exact=True).wait_for()
            assert not fake.rows["quick-5"]["eventId"] and not fake.rows["quick-5"]["assignments"]
            page.route("**/api/quick", lambda r: r.fulfill(status=503, content_type="application/json", body='{"error":"Synthetic interruption"}'))
            page.locator("#category").select_option("cat_groceries")
            page.get_by_role("button", name="Save & next").click()
            page.get_by_role("button", name="Retry save").wait_for()
            assert page.locator("#category").input_value() == "cat_groceries"
            page.unroute("**/api/quick")
            page.get_by_role("button", name="Retry save").press("Enter")
            page.get_by_text("3 of 5", exact=True).wait_for()
            assert fake.rows["quick-5"]["assignments"][0]["categoryId"] == "cat_groceries" and not errors
        finally:
            gate.set()
            browser.close()
            srv.shutdown()
            thread.join()
