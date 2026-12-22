"""Synthetic private monitor and review inputs. No request goes to a real finance service."""

import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
    key = sessions.exchange(issue(tmp_path))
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
