"""Display evidence for an individual purchase; never infer account identity from a payee or memo."""

import re
from collections import defaultdict

from importers.simplefin.client import SimpleFinError, load_mapping
from importers.simplefin.local_sync import metadata

ENDING = re.compile(r"(?:\s*(?:\((\d{4})\)|[x*•]{2,}\s*(\d{4})|ending (?:in )?(\d{4}))|\s+(\d{4}))\s*$", re.I)
PAYMENT = re.compile(r"\b(?:payment|pymt|pmt|autopay|auto pay|bill pay)\b", re.I)
ACCOUNT_TYPES = {"CASH": "Cash account", "CREDIT_CARD": "Credit card", "SECURITIES": "Investment account"}


def display_text(text, hidden):
    if not isinstance(text, str):
        return ""
    text = " ".join(text.split())
    if text.casefold() in {"null", "none", "n/a"}:
        return ""
    for token in hidden:
        if token and (text == token or len(token) >= 5):
            text = text.replace(token, "…")
    text = re.sub(r"\b(?:simplefin|monarch):\S+|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", "…", text, flags=re.I)
    text = re.sub(r"\b(?:ref(?:erence)?|trace|transaction id|conf(?:irmation)?)\s*(?:[:#=]\s*|\s+(?:no\.?\s*)?)(?=\S*\d)[\w-]+", "…", text, flags=re.I)
    text = re.sub(r"\b(?=[a-z\d-]{12,}\b)(?=[a-z\d-]*\d)[a-z\d-]+\b", "…", text, flags=re.I)
    text = re.sub(r"\d(?:[\s_()./\u2010-\u2014-]*\d){4,}", "…", text)
    return text if text.strip(" …") else ""


def sources(root):
    if not (root / "simplefin" / "account-map.json").exists():
        return {}
    result = defaultdict(list)
    for key, entry in load_mapping(root).items():
        if not isinstance(entry, dict):
            raise SimpleFinError("Invalid source account mapping")
        if entry.get("wealthfolioAccountId") and entry.get("action") != "exclude" and entry.get("localSync") is not False:
            result[entry["wealthfolioAccountId"]].append(key)
    return result


def ending(label):
    match = ENDING.search(label or "")
    return (next(g for g in match.groups() if g), match) if match else (None, None)


def account(ws, account_id, mapped, hidden, origin=None):
    native = ws.accounts.get(account_id, {})
    options = mapped.get(account_id, [])
    key = origin if origin in options else (options[0] if not origin and len(options) == 1 else None)
    source = ws.source_accounts.get(key, {})
    native_name, source_name = native.get("name") or "", source.get("name") or ""
    name = native_name or source_name
    digits, suffix = ending(name)
    source_end, source_suffix = ending(source_name)
    number = str(native.get("accountNumber") or "").strip()
    number_end = re.search(r"\d{4}$", number) if re.fullmatch(r"[xX*•\s\d-]*\d{4}", number) else None
    # A bare number at the end of a product name might be a year. Require a second source or an explicit mask.
    reported = {v for v in (number_end and number_end[0],
                digits if suffix and (not suffix[4] or digits == source_end and native_name) else None,
                source_end if source_suffix and not source_suffix[4] else None) if v}
    last = next(iter(reported)) if len(reported) == 1 else None
    if suffix and (last is not None or not suffix[4] or len(reported) > 1):
        name = name[:suffix.start()].strip(" -·")
    clean = lambda text: display_text(text, (*hidden, account_id, key, native.get("providerAccountId")))
    return {"name": clean(name), "type": ACCOUNT_TYPES.get(native.get("accountType")),
            "institution": clean(source.get("institution")), "ending": last}


def counterparts(ws, ids):
    wanted = {ws.rows[i]["sourceGroupId"] for i in ids if ws.rows[i].get("sourceGroupId")}
    groups = defaultdict(list)
    if wanted:
        for r in ws.client.get("/spending/cash-activities"):
            if r.get("sourceGroupId") in wanted:
                groups[r["sourceGroupId"]].append(r)
    result = {}
    for pair in groups.values():
        if len(pair) != 2 or {r["activityType"] for r in pair} != {"TRANSFER_IN", "TRANSFER_OUT"}:
            continue
        a, b = pair
        if a["accountId"] != b["accountId"] and all(r.get("status") == "POSTED" for r in pair):
            result[a["id"]], result[b["id"]] = b["accountId"], a["accountId"]
    return result


def describe(ws, i, mapped, linked):
    r = ws.rows[i]
    raw = ws.raw.get(r.get("idempotencyKey"), {})
    origin = raw.get("sourceAccount")
    native = ws.accounts.get(r["accountId"], {})
    number = str(native.get("accountNumber") or "")
    hidden = tuple(v for v in (i, r["accountId"], r.get("idempotencyKey"), r.get("sourceGroupId"), r.get("sourceRecordId"),
                   origin, raw.get("id"), native.get("providerAccountId"), number if len(number) > 4 else None) if isinstance(v, str))
    clean = lambda s: display_text(s, hidden)
    src = account(ws, r["accountId"], mapped, hidden, origin)
    original = raw.get("description") or (metadata(r).get("simplefin") or {}).get("description") or ws.descriptions.get(r.get("idempotencyKey"))
    descriptor = clean(original)
    title = clean(ws.display[i]) or clean(raw.get("payee")) or "Purchase"
    fields, seen = [], {title.casefold()}
    for label, value in (("Statement", descriptor), ("Payee", clean(raw.get("payee"))),
                         ("Memo", clean(raw.get("memo"))), ("Note", clean(r.get("notes")))):
        if value and value.casefold() not in seen:
            fields.append([label, value])
            seen.add(value.casefold())
    t = r["activityType"]
    card = src["type"] == "Credit card"
    payment = bool(PAYMENT.search(descriptor or clean(r.get("notes"))))
    if t == "WITHDRAWAL":
        kind = "Card charge" if card else ("Withdrawal · payment described" if payment else "Withdrawal")
    elif t == "CREDIT":
        kind = "Refund" if re.search(r"\brefund\b", descriptor or clean(r.get("notes")), re.I) else "Credit"
    elif t == "TRANSFER_IN" and card and payment:
        kind = "Card payment received"
    else:
        kind = {"TRANSFER_OUT": "Transfer out", "TRANSFER_IN": "Transfer in", "FEE": "Fee",
                "EXPENSE": "Expense", "REFUND": "Refund"}.get(t, "Transaction")
    peer = account(ws, linked[i], mapped, hidden) if i in linked else None
    member = ws.cardmember.get(i, {}).get("value")
    return {"merchant": title, "account": src, "kind": kind, "details": fields, "counterpart": peer,
            "counterpartLabel": "Linked source" if t == "TRANSFER_IN" else "Linked destination",
            "unlinkedPayment": not peer and ((payment and t == "WITHDRAWAL" and not card) or t == "TRANSFER_OUT"),
            "cardmember": member if member in ws.spenders else None}
