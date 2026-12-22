"""Read the last actual local import independently of Docker or the labeler."""

import json
import os
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from importers.simplefin.local_sync import INSTITUTION_SIGN_IN
from importers.simplefin.schedule import STALE, crash_marker, labels_due


def settings(root):
    env = root / "compose.env"
    values = {k: os.environ[k] for k in ("TZ", "SYNC_AT") if os.environ.get(k)}
    if env.is_file():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            k, _, v = line.partition("=")
            if k in {"TZ", "SYNC_AT", "WF_PORT"}:
                values[k] = v.strip().strip("\"'")
    return values


def status(root, now=None):
    cfg = settings(root)
    zone = ZoneInfo(cfg.get("TZ") or "UTC")
    now = (now or datetime.now(timezone.utc)).astimezone(zone)
    at = time.fromisoformat(cfg.get("SYNC_AT") or "06:00")
    slot = datetime.combine(now.date(), at, zone)
    if slot > now:
        slot -= timedelta(days=1)
    path = root / "simplefin" / "local-last-sync.json"
    result = {"lastRun": None, "schedule": "No completed import on record", "issues": []}
    if not path.is_file():
        if crash_marker(root).is_file():
            result["issues"].append(["Import failed", "The last attempt did not finish."])
        return result
    last = datetime.fromtimestamp(path.stat().st_mtime, zone)
    age = (now.timestamp() - last.timestamp()) / 60
    grace = timedelta(minutes=15)
    result.update(lastRun=last.isoformat(timespec="minutes"), ageMinutes=int(age))
    if age < -1:
        result["schedule"] = "Check clock: saved run is in the future"
    elif last < slot:
        result["schedule"] = "Daily update due" if now <= slot + grace else "Daily update missed"
    elif last > slot + grace:
        result["schedule"] = "Daily update completed late"
    else:
        result["schedule"] = "Daily update completed on time"
    result["staleRun"] = age * 60 > STALE.total_seconds()
    issues = result["issues"]
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(report, dict) or not all(
            isinstance(report.get(k), list) for k in ("errors", "warnings", "accounts")
        ):
            raise ValueError("incomplete diagnostic fields")
        errors, warnings = report["errors"], report["warnings"]
        if not all(isinstance(v, str) for v in errors + warnings):
            raise ValueError("invalid diagnostics")
        # Older actual runs recorded connection sign-in notices as errors. Never rewrite their history.
        auth = [
            s
            for s in errors + warnings
            if INSTITUTION_SIGN_IN.fullmatch(s.split(" Review the institution sign-in")[0].strip())
        ]
        if auth:
            issues.append(
                [
                    "Institution sign-in",
                    f"{len(auth)} nonblocking notice(s). Other accounts can update.",
                    [s.split(" Review the institution sign-in")[0] for s in auth],
                ]
            )
        discrepancies = [
            s
            for s in errors
            if s.startswith("Wealthfolio values did not settle to source balances:")
            or "does not reconcile with the source" in s
        ]
        if discrepancies:
            issues.append(["Balance discrepancy", "Reported separately from sign-in notices.", discrepancies])
        other = [s for s in errors if s not in auth and s not in discrepancies]
        if other:
            issues.append(["Import error", f"{len(other)} issue(s) in the saved run.", other])
        dated = {}
        for a in report["accounts"]:
            if not isinstance(a, dict) or not a.get("balanceDate"):
                raise ValueError("missing observation date")
            dated[a.get("name") or "Unnamed account"] = date.fromisoformat(a["balanceDate"])
        # Source names and Wealthfolio display names may differ. The importer already reported
        # every old source date at run time; don't count its native observation a second time.
        source_dates = {}
        for w in warnings:
            if match := re.fullmatch(r"(.+): balance is dated (\d{4}-\d\d-\d\d)", w):
                source_dates[match[1]] = date.fromisoformat(match[2])
        dated = {**{k: d for k, d in dated.items() if d not in source_dates.values()}, **source_dates}
        other_warnings = [
            w for w in warnings if w not in auth and not re.fullmatch(r".+: balance is dated \d{4}-\d\d-\d\d", w)
        ]
        stale = sorted(f"{name} · {d.isoformat()}" for name, d in dated.items() if (now.date() - d).days > 3)
        if stale:
            issues.append(["Stale balances", "Last reported more than three days ago.", stale])
        elif not dated:
            issues.append(["Observation dates unavailable", "Account freshness could not be verified."])
        if other_warnings:
            issues.append(["Other import warnings", "Advisories from the last completed import.", other_warnings])
    except (ValueError, TypeError, OSError):
        issues.append(["Report incomplete", "The saved run cannot establish the remaining checks."])
    crash = crash_marker(root)
    if crash.exists() and crash.stat().st_mtime >= last.timestamp():
        issues.append(
            ["Import failed", "A later attempt did not finish; the date above is the previous completed run."]
        )
    if labels_due(root, last.timestamp()):
        pending = (root / "labels" / "apply-pending").exists()
        issues.append(
            [
                "Label pass incomplete" if pending else "Labels behind",
                "No completed label pass is recorded for the last import.",
            ]
        )
    return result
