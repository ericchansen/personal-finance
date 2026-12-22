"""Five recent individual purchases; review is read-only until one choice is clicked."""

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from importers.simplefin.client import SimpleFinError
from importers.simplefin.wealthfolio_client import WealthfolioError
from labeling import reviewcontext
from labeling.features import merchant_key, raw_index
from labeling.workspace import FIELD, SPENDING, Workspace, rule_matches, spending_rows


class QuickWorkspace(Workspace):
    """Read current review evidence, not the training set. The full labeler keeps its own workspace."""
    auto_apply = False

    def refresh(self):
        self.accounts = {a["id"]: a for a in self.client.list_accounts()}
        self.categories = {c["id"]: c for c in self.client.get(f"/taxonomies/{SPENDING}")["categories"]}
        self.event_value = {eid: name for name, eid in self.config.get("events", {}).items()}
        today = datetime.now(self.zone).replace(hour=0, minute=0, second=0, microsecond=0)
        # Include neighboring posting days so an ambiguous issuer match cannot become unique.
        query = "?" + urlencode({"startDate": (today - timedelta(days=36)).isoformat(),
                                 "endDate": (today + timedelta(days=7)).isoformat()})
        self.rows = {}
        for r in spending_rows(self.client, query):
            r["categoryIds"] = self._categories(r)
            r["sourceNotes"] = r.get("notes") or ""
            r["notes"] = r["sourceNotes"] or self.descriptions.get(r.get("idempotencyKey"))
            self.rows[r["id"]] = r
        source_keys = {k for r in self.rows.values() if (k := r.get("idempotencyKey") or "").startswith("simplefin:")}
        # The view separately reports an unavailable map; keep reviewing native data in that case.
        try:
            mapped = reviewcontext.sources(self.data_dir)
            source_ids = {s for r in self.rows.values() for s in mapped.get(r["accountId"], [])}
        except SimpleFinError:
            source_ids = set()
        self.load_sources(source_keys, source_ids)
        self.merchant = {i: merchant_key(r.get("notes")) for i, r in self.rows.items()}
        self._identify()
        self.cardmember = self._cardmembers()
        self.rules = sorted(self.client.get("/spending/rules"), key=lambda r: -r.get("priority", 0))
        self.rule_by_id = {r["id"]: r for r in self.rules}
        self.native = {}
        self.blind = super().check_ids()
        self.blind_exact = False

    def check_ids(self):
        return self.blind

    def ensure_fresh(self):
        # Writes always revalidate native state, input config, private overrides and blind membership.
        self.load()

    def prepare(self, ids):
        # A row outside the bottom k hashes of a subset cannot be in the global bottom k.
        # Resolve the exact global sample only when a candidate could overlap it.
        if not self.blind_exact and set(ids).intersection(self.blind):
            accounts = set(self.config.get("checkAccounts", []))
            all_shared = spending_rows(self.client, "?" + urlencode([("accountIds", a) for a in accounts]))
            pool = sorted((r["id"] for r in all_shared if r["accountId"] in accounts),
                          key=lambda i: hashlib.sha1(i.encode()).hexdigest())
            self.blind = pool[:int(self.config.get("checkSize", 100))]
            self.blind_exact = True
        for i in ids:
            r = self.rows[i]
            match = next((v for v in self.rules if v.get("categoryId") and rule_matches(v, r, r["sourceNotes"])), None)
            if match:
                self.native[i] = match["id"]

    def load_evidence(self, ids):
        """Only a displayed hint with an older citation needs a historical lookup."""
        missing = set(ids) - self.rows.keys()
        if not missing:
            return
        records = spending_rows(self.client)
        shared = self.config.get("checkAccounts", [])
        pool = sorted((r["id"] for r in records if r["accountId"] in shared), key=lambda i: hashlib.sha1(i.encode()).hexdigest())
        self.blind = pool[:int(self.config.get("checkSize", 100))]
        self.blind_exact = True
        cited = [r for r in records if r["id"] in missing]
        keys = {k for r in cited if (k := r.get("idempotencyKey") or "").startswith("simplefin:") and k not in self.raw}
        if keys:
            self.raw.update(raw_index(self.data_dir, wanted=keys)[0])
        for r in cited:
            i = r["id"]
            r["categoryIds"] = self._categories(r)
            r["notes"] = r.get("notes") or self.descriptions.get(r.get("idempotencyKey"))
            self.rows[i] = r
            self.merchant[i] = merchant_key(r.get("notes"))
            self.display[i] = self.names.get(self.merchant[i], self.merchant[i])
            self.features[i] = self._row_features(i)

    def refetch(self, ids):
        dates = [datetime.fromisoformat(self.rows[i]["activityDate"]) for i in ids if i in self.rows]
        if not dates:
            return set()
        return super().refetch(ids, "?" + urlencode({"startDate": min(dates).isoformat(), "endDate": max(dates).isoformat()}))

    def _exports(self):
        inputs = [(self.data_dir / src["file"]) for src in self.config.get("descriptionFiles", [])]
        stamp = (json.dumps(self.config.get("descriptionFiles")), tuple(p.stat().st_mtime_ns if p.exists() else None for p in inputs))
        if getattr(self, "_export_stamp", None) != stamp:
            self._export_data = super()._exports()
            self._export_stamp = stamp
        return self._export_data


def prescribed(ws, i):
    return (ws.foreign_event(i) or ws.shown(i) != ws.applied.get(i)
            or any(e["source"] in ("user", "merchant", "wealthfolio-ui")
                   for e in ws.ledger.candidates(FIELD, i, ws.merchant[i])))


def recent(ws, today=None, *, blind=None):
    today = today or datetime.now(ws.zone).date()
    blind = set(ws.check_ids() if blind is None else blind) | {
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
    if isinstance(ws, QuickWorkspace):
        ws.load_evidence(e["activityId"] for s in candidates for e in s.get("evidence", []))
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
    pool = set(recent(ws, blind=())) - set(skip)
    if only is not None:
        pool.intersection_update(only)
    ordered = sorted(pool, key=lambda i: (ws.rows[i]["activityDate"], i), reverse=True)
    if isinstance(ws, QuickWorkspace):
        ws.prepare(ordered[:5])
    held = set(ws.check_ids())
    ids = [i for i in ordered if i not in held][:5]
    if isinstance(ws, QuickWorkspace):
        ws.prepare([i for i in ids if i not in ordered[:5]])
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
        rule_hint = bool(native)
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
                "categoryHintSource": "Matching rule" if rule_hint else "Same merchant",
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


class Changed(ValueError):
    pass


def change(ws, body):
    i = body["id"]
    choices = body.get("choices") if "choices" in body else {body["field"]: body["value"]}
    if not isinstance(choices, dict) or not choices or choices.keys() - {FIELD, "category"}:
        raise ValueError("Choose a person or a category first.")
    action = body.get("action") or uuid.uuid4().hex
    if not isinstance(action, str) or not re.fullmatch(r"[a-f0-9-]{16,40}", action):
        raise ValueError("Invalid review action.")
    wanted = hashlib.sha256(json.dumps([i, body["state"], choices], sort_keys=True).encode()).hexdigest()
    prior = [e for e in ws.ledger.entries if e.get("action") == action]
    if prior:
        if any(e.get("request") != wanted for e in prior) or not all(e in ws.ledger.live for e in prior):
            raise Changed("That review action has changed. Reload this purchase.")
        return receipt(action, [e["field"] for e in prior], choices)
    if isinstance(ws, QuickWorkspace):
        ws.prepare([i] if i in ws.rows else [])
    if i not in ws.refetch([i]) or i not in recent(ws) or body.get("state") != state(ws, i):
        raise Changed("This purchase changed. Reload it before saving.")
    r = ws.rows[i]
    if FIELD in choices and (choices[FIELD] not in ws.config["events"] or r.get("eventId") or prescribed(ws, i)):
        raise Changed("The beneficiary is already set or protected. Reload this purchase.")
    if "category" in choices and (choices["category"] not in ws.categories or r["categoryIds"] or r["splits"]):
        raise Changed("The category is already set or protected. Reload this purchase.")

    done = []
    # The native app has separate event and assignment endpoints. Journal each acknowledged leg
    # under one action, so an interrupted pair is recoverable, not presented as an atomic success.
    for field in (FIELD, "category"):
        if field not in choices:
            continue
        value = choices[field]
        entry = {"field": field, "activityId": i, "source": "user", "value": value, "by": ws.by,
                 "action": action, "request": wanted}
        try:
            if field == FIELD:
                entry["previousEvent"] = r.get("eventId")
                event = ws.config["events"][value]
                ws.client.put(f"/spending/cash-activities/{i}/event", {"eventId": event})
                r["eventId"] = event
                ws.applied[i] = value
                ws._save_applied()
            else:
                if done and (i not in ws.refetch([i]) or r["categoryIds"] or r["splits"] or ws.shown(i) != choices[FIELD]):
                    return receipt(action, done, choices)
                ws.client.put(f"/spending/activities/{i}/assignments", {"taxonomyId": SPENDING, "categoryId": value})
                entry["previous"] = {i: None}
                r["categoryIds"] = [value]
            ws.ledger.append([entry])
            done.append(field)
        except (WealthfolioError, OSError):
            if done:
                return receipt(action, done, choices)
            raise
    return receipt(action, done, choices)


def receipt(action, saved, choices):
    return {"action": action, "saved": saved, "partial": set(saved) != set(choices)}


def undo(ws, action):
    entries = ws.ledger.last_action(ws.by)
    if not action or not entries or any(e.get("action") != action or not e.get("request") for e in entries):
        raise Changed("A newer decision exists, or this one was already undone. Reload the review.")
    i = entries[0]["activityId"]
    if i not in ws.refetch([i]):
        raise Changed("This purchase is no longer available.")
    r = ws.rows[i]
    for e in entries:
        if (ws.shown(i) != e["value"] if e["field"] == FIELD else r["categoryIds"] != [e["value"]] or r["splits"]):
            raise Changed("This decision changed. Nothing was undone.")
    for e in reversed(entries):
        if e["field"] == FIELD:
            ws.client.put(f"/spending/cash-activities/{i}/event", {"eventId": e["previousEvent"]})
            r["eventId"] = e["previousEvent"]
            ws.applied[i] = ws.shown(i)
            ws._save_applied()
        else:
            ws.client.delete(f"/spending/activities/{i}/assignments/{SPENDING}")
            r["categoryIds"] = []
        ws.ledger.append([{"field": e["field"], "reverts": e["seq"], "by": ws.by}])
    return {"undone": len(entries)}
