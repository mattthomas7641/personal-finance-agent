"""Deterministic insights. No LLM: these are facts the agent and dashboard can rely on."""
from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import date, timedelta

from sqlmodel import select

from app.config import NON_SPEND, load_config
from app.categorize import normalize
from app.db import session
from app.models import Txn


def _txns(since: date | None = None) -> list[Txn]:
    with session() as s:
        q = select(Txn)
        if since:
            q = q.where(Txn.date >= since)
        return s.exec(q.order_by(Txn.date)).all()


# Billing cycles: (name, min gap, max gap, charges a year, charges needed to call it recurring)
CADENCES = [("weekly", 5, 9, 52, 3), ("every 2 weeks", 12, 18, 26, 3), ("monthly", 24, 37, 12, 3),
            ("quarterly", 80, 100, 4, 2), ("yearly", 350, 380, 1, 2)]
NOT_SUBSCRIPTIONS = ("Groceries", "Dining", "Coffee", "Transport")  # regular habits, not bills
# Amounts that change every time only look like a bill in these categories (cloud, phone, utilities). Elsewhere,
# say Shopping, a roughly monthly charge of a different amount is just someone who shops about once a month.
VARIABLE_OK = ("Subscriptions", "Utilities", "Fees & Interest", "Other", "")


def cadence_of(gaps: list[int]) -> tuple | None:
    """The billing cycle that fits the most recent gaps between charges (the last three), if any does."""
    recent = gaps[-3:]
    for c in CADENCES:
        if all(c[1] <= g <= c[2] for g in recent):
            return c
    return None


def _cycle(ts: list[Txn]) -> tuple[tuple | None, list[Txn]]:
    """(billing cycle, the charges on it). One stray charge (a top-up, an extra purchase from the same merchant)
    is tolerated: if the series only fits with exactly one recent charge left out, that charge is set aside."""
    def gaps(xs):
        return [(b.date - a.date).days for a, b in zip(xs, xs[1:])]
    cyc = cadence_of(gaps(ts)) if len(ts) > 1 else None
    if cyc or len(ts) < 4:
        return cyc, ts
    for i in range(len(ts) - 1, max(len(ts) - 5, 0), -1):
        rest = ts[:i] + ts[i + 1:]
        if (cyc := cadence_of(gaps(rest))):
            return cyc, rest
    return None, ts


def _price_clusters(ts: list[Txn], spread: float = 0.15) -> list[list[Txn]]:
    """Charges grouped by price: each group holds amounts within `spread` of its smallest. Dates stay sorted."""
    clusters: list[list[Txn]] = []
    for t in sorted(ts, key=lambda t: t.amount):
        if clusters and t.amount <= clusters[-1][0].amount * (1 + spread):
            clusters[-1].append(t)
        else:
            clusters.append([t])
    return [sorted(c, key=lambda t: t.date) for c in clusters if len(c) >= 3]


def _recurring_item(key: str, ts: list[Txn], latest: date) -> dict | None:
    """The subscription these charges form, or None if they don't repeat on a billing cycle."""
    cyc, ts = _cycle(ts)
    if not cyc or len(ts) < cyc[4]:
        return None
    gaps = [(b.date - a.date).days for a, b in zip(ts, ts[1:])]
    name, lo, hi, per_year, _ = cyc
    amounts = [round(t.amount, 2) for t in ts]
    cur = amounts[-1]
    recent = amounts[-3:]
    variable = max(recent) > min(recent) * 1.15 + 0.5  # usage-based (cloud, utilities-like)
    if variable and ts[-1].category not in VARIABLE_OK:
        return None
    # A price change = a stable old price (2+ charges) followed by a stable new price (2+ charges).
    prev, changed_on = None, None
    if not variable:
        for i in range(2, len(amounts) - 1):
            if (amounts[i] == amounts[i + 1] == cur and amounts[i - 1] == amounts[i - 2] != cur
                    and all(a == cur for a in amounts[i:])):
                prev, changed_on = amounts[i - 1], ts[i].date
                break
    typical = round(sum(recent) / len(recent), 2) if variable else cur
    step = round(sum(gaps[-3:]) / len(gaps[-3:]))
    history, last_amt = [], None
    for t in ts:  # each distinct price and when it started
        if round(t.amount, 2) != last_amt:
            history.append({"amount": round(t.amount, 2), "since": t.date.isoformat()})
            last_amt = round(t.amount, 2)
    return {
        "key": key, "cadence": name, "cadence_days": step, "per_year": per_year, "variable": variable,
        "history": history[-6:], "next_expected": (ts[-1].date + timedelta(days=step)).isoformat(),
        "merchant": ts[-1].merchant or key.title(), "category": ts[-1].category, "amount": typical,
        "previous_amount": round(prev, 2) if prev is not None else None,
        "price_changed_on": changed_on.isoformat() if changed_on else None,
        "annual_cost": round(typical * per_year, 2), "charges": len(ts), "last_charged": ts[-1].date.isoformat(),
        "first_charged": ts[0].date.isoformat(),
        "active": (latest - ts[-1].date).days <= hi * 1.5 + 5,
    }


def recurring(txns: list[Txn] | None = None) -> list[dict]:
    """Charges that repeat on a regular cycle (weekly, every 2 weeks, monthly, quarterly or yearly).
    Fixed prices report price changes; usage-based bills (amounts that vary) report their average."""
    txns = txns if txns is not None else _txns()
    eligible = [t for t in txns if t.amount > 0 and not t.pending and t.category not in NON_SPEND
                and t.category not in NOT_SUBSCRIPTIONS and not getattr(t, "tag", "")]
    by_key: dict[str, list[Txn]] = defaultdict(list)
    for t in eligible:
        by_key[normalize(t.raw_name)].append(t)
    # Some billers put a new reference code in every description ("CLOUD 7SNZF3 ...", "CLOUD B4NQWZ ..."), so no
    # two charges share a descriptor. Those leftovers are grouped by merchant name as a second pass.
    by_merchant: dict[str, list[Txn]] = defaultdict(list)
    for key, ts in by_key.items():
        if len(ts) == 1 and ts[0].merchant:
            by_merchant["merchant:" + ts[0].merchant.upper()].append(ts[0])
    groups = list(by_key.items()) + [(k, ts) for k, ts in by_merchant.items() if len(ts) > 1]
    latest = max((t.date for t in txns), default=date.today())
    out = []
    for key, ts in groups:
        ts.sort(key=lambda t: t.date)
        found = _recurring_item(key, ts, latest)
        if found:
            out.append(found)
            continue
        # Several plans billed under one description (two accounts with the same service, or a plan that was
        # upgraded) interleave into an irregular series. Split it by price and check each price on its own.
        for cluster in _price_clusters(ts):
            mid = sorted(t.amount for t in cluster)[len(cluster) // 2]
            found = _recurring_item(f"{key}~{mid:.2f}", cluster, latest)
            if found:
                out.append(found)
    return sorted(out, key=lambda r: -r["annual_cost"])


def duplicates(txns: list[Txn] | None = None, window_days: int = 2) -> list[dict]:
    """Same normalized merchant + same amount within `window_days`, excluding recurring bills."""
    txns = txns if txns is not None else _txns()
    seen: dict[tuple, Txn] = {}
    out = []
    for t in sorted(txns, key=lambda t: t.date):
        if t.amount <= 0 or t.category in NON_SPEND or t.pending:
            continue
        k = (normalize(t.raw_name), round(t.amount, 2))
        if k in seen and (t.date - seen[k].date).days <= window_days:
            out.append({"merchant": t.merchant or k[0].title(), "amount": t.amount, "dates": [seen[k].date.isoformat(), t.date.isoformat()],
                        "ids": [seen[k].id, t.id]})
        seen[k] = t
    return out


def unusual(txns: list[Txn] | None = None, z: float = 3.5, min_amount: float = 150) -> list[dict]:
    """Single charges far above that category's typical charge (robust z-score on median/MAD)."""
    txns = txns if txns is not None else _txns()
    by_cat: dict[str, list[float]] = defaultdict(list)
    for t in txns:
        if t.amount > 0 and t.category not in NON_SPEND:
            by_cat[t.category].append(t.amount)
    stats = {}
    for c, xs in by_cat.items():
        if len(xs) >= 8:
            med = statistics.median(xs)
            mad = statistics.median(abs(x - med) for x in xs) or 1.0
            stats[c] = (med, mad)
    out = []
    for t in txns:
        if t.category in stats and t.amount >= min_amount and not t.tag:
            med, mad = stats[t.category]
            score = 0.6745 * (t.amount - med) / mad
            if score >= z:
                out.append({"id": t.id, "merchant": t.merchant, "category": t.category, "amount": t.amount,
                            "date": t.date.isoformat(), "typical": round(med, 2)})
    return sorted(out, key=lambda r: -r["amount"])


def month_summary(month: str | None = None) -> dict:
    """Spend by category for a month (YYYY-MM), income, net, and budget pacing."""
    txns = _txns()
    if not txns:
        return {"month": month, "categories": [], "spend": 0, "income": 0, "net": 0}
    month = month or max(t.date for t in txns).strftime("%Y-%m")
    cur = [t for t in txns if t.date.strftime("%Y-%m") == month]
    spend: dict[str, float] = defaultdict(float)
    income = 0.0
    for t in cur:
        if t.category == "Income":
            income += -t.amount
        elif t.category not in NON_SPEND:
            spend[t.category or "Uncategorized"] += t.amount
    from app.planning import budgets as db_budgets
    budgets = db_budgets() or (load_config().get("budgets") or {})
    y, m = map(int, month.split("-"))
    days_in = ((date(y + (m == 12), m % 12 + 1, 1)) - date(y, m, 1)).days
    in_progress = month == date.today().strftime("%Y-%m")
    last_day = date.today().day if in_progress else days_in
    cats = []
    for c, v in sorted(spend.items(), key=lambda kv: -kv[1]):
        b = budgets.get(c)
        cats.append({"category": c, "spent": round(v, 2), "budget": b,
                     "projected": round(v / last_day * days_in, 2) if last_day < days_in else round(v, 2),
                     "over": bool(b and v > b)})
    total = sum(spend.values())
    return {"month": month, "categories": cats, "spend": round(total, 2), "income": round(income, 2),
            "net": round(income - total, 2), "partial": in_progress}


def all_insights() -> dict:
    txns = _txns()
    subs = recurring(txns)
    return {
        "subscriptions": subs,
        "price_increases": [s for s in subs if s["previous_amount"] is not None and s["amount"] > s["previous_amount"]],
        "duplicates": duplicates(txns),
        "unusual": unusual(txns),
    }


def months() -> list[str]:
    return sorted({t.date.strftime("%Y-%m") for t in _txns()}, reverse=True)





def alerts(ins: dict | None = None) -> list[dict]:
    """The "Needs a look" list: price increases, possible duplicates and unusually large charges, minus the ones
    you've dismissed. Each has a stable key so a dismissal sticks."""
    from app.db import session
    from app.models import Dismissal

    ins = ins or all_insights()
    with session() as s:
        gone = {d.key for d in s.exec(select(Dismissal)).all()}
    out = []
    for p in ins["price_increases"]:
        out.append({"key": f"price:{p['key']}:{p['amount']}", "tone": "warn", "kind": "Price increase", "merchant": p["merchant"],
                    "text": f"${p['previous_amount']:,.2f} → ${p['amount']:,.2f} since {p['price_changed_on']}"})
    for d in ins["duplicates"]:
        out.append({"key": f"dup:{':'.join(d['ids'])}", "tone": "bad", "kind": "Possible duplicate", "merchant": d["merchant"],
                    "text": f"${d['amount']:,.2f} on {' and '.join(d['dates'])}"})
    for u in ins["unusual"][:5]:
        out.append({"key": f"big:{u['id']}", "txn_id": u["id"], "tone": "info", "kind": "Large charge",
                    "merchant": u["merchant"], "text": f"${u['amount']:,.2f} on {u['date']} (usual {u['category']}: ${u['typical']:,.2f})"})
    return [a for a in out if a["key"] not in gone]
