"""Five recent individual purchases; review is read-only until one choice is clicked."""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from importers.simplefin.client import SimpleFinError
from labeling import reviewcontext
from labeling.workspace import FIELD


def prescribed(ws, i):
    return (ws.foreign_event(i) or ws.shown(i) != ws.applied.get(i)
            or any(e["source"] in ("user", "merchant", "wealthfolio-ui")
                   for e in ws.ledger.candidates(FIELD, i, ws.merchant[i])))


def recent(ws, today=None):
    today = today or datetime.now(ws.zone).date()
    blind = set(ws.check_ids()) | {
        e["activityId"] for e in ws.ledger.entries if e.get("check") and e.get("activityId")
    }
    return [
        i
        for i, row in ws.rows.items()
        if i not in blind
        and not ws.foreign_event(i)
        and row.get("visibleSpendingAmount", 0) > 0 and not row["activityType"].startswith("TRANSFER")
        and today - timedelta(days=29)
        <= datetime.fromisoformat(row["activityDate"]).astimezone(ws.zone).date()
        <= today
        and ((not row.get("eventId") and not prescribed(ws, i)) or not row["categoryIds"])
    ]


def state(ws, i):
    r = ws.rows[i]
    fields = [r["accountId"], r.get("eventId"), r["categoryIds"], r.get("updatedAt"),
              r["activityDate"], str(r["amount"]), r.get("notes")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def saved_hints(ws, ids):
    path = ws.dir / "beneficiary-suggestions.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))["suggestions"]
    stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    candidates = [s for s in data if s.get("activityId") in ids and s.get("beneficiary") in ws.spenders]
    blind = set(ws.check_ids()) | {e.get("activityId") for e in ws.ledger.entries if e.get("check")}

    def corroborated(i, value, ref):
        j = ref["activityId"]
        if j == i or j not in ws.rows or j in blind or ws.shown(j) != value:
            return False
        choice = ws.resolve(j, training=True) or {}
        if (choice.get("by") != "labeling serve" or choice.get("source") not in ("merchant", "user")
                or choice.get("accepted") or choice.get("value") != value
                or datetime.fromisoformat(choice["at"]) > stamp
                or ref.get("scope") != ("merchant" if choice["source"] == "merchant" else "purchase")):
            return False
        shared = set(ws.features[i]) & set(ws.features[j])
        supported = {kind for prefix, kind in (("m:", "merchant"), ("w:", "description terms"), ("mcc:", "merchant code"), ("cat:", "category"))
                     if any(f.startswith(prefix) for f in shared)}
        def band(row):
            return sum(abs(float(row["amount"])) >= n for n in (25, 100, 500))
        if band(ws.rows[i]) == band(ws.rows[j]):
            supported.add("amount band")
        cited = set(ref.get("matches", []))
        return bool(cited - {"category", "amount band"}) and cited <= supported

    hints = {}
    for s in candidates:
        i, value = s["activityId"], s["beneficiary"]
        r = ws.rows[i]
        if (
            r.get("eventId")
            or prescribed(ws, i)
            or s.get("date") != r["activityDate"][:10]
            or s.get("merchant") != ws.display[i]
            or not r.get("updatedAt")
            or datetime.fromisoformat(r["updatedAt"]) > stamp
        ):
            continue
        named = {v for v in ws.spenders if re.search(r"\b(?:for|beneficiary\s*:)\s+" + re.escape(v) + r"\b", r.get("notes") or "", re.I)}
        evidence = s.get("evidence") or []
        if named == {value} or (not named and evidence and all(corroborated(i, value, e) for e in evidence)):
            hints[i] = value
    return hints


def view(ws, skip=(), only=None):
    pool = set(recent(ws)) - set(skip)
    if only is not None:
        pool.intersection_update(only)
    ids = sorted(pool, key=lambda i: (ws.rows[i]["activityDate"], i), reverse=True)[:5]
    hint_notice = ""
    try:
        suggestions = saved_hints(ws, ids)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        suggestions = {}
        hint_notice = "Saved suggestions could not be read. You can still choose labels."
    try:
        mapped = reviewcontext.sources(ws.data_dir)
    except SimpleFinError:
        mapped = {}
        hint_notice = (hint_notice + " Account mapping unavailable; bank details could not be verified.").strip()
    linked = reviewcontext.counterparts(ws, ids)
    rows = []
    for i in ids:
        r = ws.rows[i]
        category = r["categoryIds"]
        native = ws.rule_by_id.get(ws.native.get(i), {}).get("categoryId")
        if not category and not native and ws.merchant[i]:
            same = {c for j, k in ws.merchant.items() if k == ws.merchant[i] for c in ws.rows[j]["categoryIds"]}
            native = next(iter(same)) if len(same) == 1 else None
        explicit = prescribed(ws, i)
        resolved = ws.resolve(i)
        shown = ws.shown(i)
        spender = shown or ((resolved or {}).get("value") if explicit else None)
        origin = (resolved or {}).get("source") if spender and spender == (resolved or {}).get("value") else None
        if shown and shown != ws.applied.get(i):
            origin = "wealthfolio-ui"
        by = {"account": "Account default · not confirmed", "cardmember": "Cardmember match · not confirmed",
              "model": "Model assignment · not confirmed", "user": "Household decision",
              "merchant": "Household merchant rule", "wealthfolio-ui": "Set in Wealthfolio"}.get(origin)
        rows.append(
            {
                "id": i,
                **reviewcontext.describe(ws, i, mapped, linked),
                "date": r["activityDate"][:10],
                "amount": r["visibleSpendingAmount"],
                "currency": r["currency"],
                "spender": spender,
                "spenderBy": by or ("Recorded event · source unverified" if spender else None),
                "chooseSpender": not r.get("eventId") and not explicit,
                "suggestedSpender": suggestions.get(i),
                "categories": category,
                "chooseCategory": not category,
                "suggestedCategory": native if not category else None,
                "state": state(ws, i),
            }
        )
    return {
        "rows": rows,
        "spenders": ws.spenders,
        "hintNotice": hint_notice,
        "categories": {
            i: ((ws.categories[c["parentId"]]["name"] + " / ") if c.get("parentId") in ws.categories else "")
            + c["name"]
            for i, c in ws.categories.items()
        },
    }


def change(ws, body):
    i = body["id"]
    if i not in ws.refetch([i]) or i not in recent(ws) or body.get("state") != state(ws, i):
        raise ValueError("This purchase changed. Refresh the review before choosing.")
    value, field = body["value"], body["field"]
    if (
        field == FIELD
        and value in ws.spenders
        and not ws.rows[i].get("eventId")
        and not prescribed(ws, i)
    ):
        return ws.label(value, ids=[i], remember_event=True)
    r = ws.rows[i]
    if field == "category" and value in ws.categories and not r["categoryIds"] and not r["splits"]:
        return ws.categorize(value, ids=[i])
    raise ValueError("This choice is already set or protected. Refresh the review.")
