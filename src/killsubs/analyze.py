"""Turn extracted events into a list of subscriptions. Pure, deterministic, local."""
from __future__ import annotations

import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Iterable

from .models import BillingPeriod, Category, Event, EventType, ExtractedEvent, Status, Subscription

PERIOD_DAYS = {
    BillingPeriod.daily: 1, BillingPeriod.weekly: 7, BillingPeriod.monthly: 30.44,
    BillingPeriod.quarterly: 91.3, BillingPeriod.half_yearly: 182.6, BillingPeriod.yearly: 365.25,
}
_CADENCE_BANDS = [
    (BillingPeriod.daily, 0.5, 1.6), (BillingPeriod.weekly, 5, 9), (BillingPeriod.monthly, 25, 36),
    (BillingPeriod.quarterly, 80, 100), (BillingPeriod.half_yearly, 165, 200), (BillingPeriod.yearly, 340, 390),
]
CHARGE_TYPES = {EventType.charge, EventType.renewal, EventType.one_time_purchase}
RECURRING_TYPES = {EventType.renewal, EventType.pre_debit_notice, EventType.mandate_setup,
                   EventType.subscription_confirmation, EventType.trial_started, EventType.trial_ending}
SECONDARY_CATEGORIES = {Category.loan_emi, Category.investment, Category.insurance, Category.credit_card_bill}
EXCLUDED_UNLESS_EXPLICIT = {Category.transfer, Category.shopping}
_GENERIC_TOKENS = {"google", "apple", "amazon", "microsoft", "jio", "airtel", "vi", "bsnl", "the", "my", "app"}
_PREFIXES = re.compile(r"^(?:google\s*\*|paypal\s*\*|razorpay\s*\*?|payu\s*\*?|sq\s*\*|apple\.com/bill\s*|www\.)", re.I)
_SUFFIX_WORDS = {
    "pvt", "private", "ltd", "limited", "llc", "inc", "co", "corp", "corporation", "india", "technologies",
    "technology", "tech", "services", "service", "entertainment", "digital", "media", "online", "com", "in",
    "net", "subscription", "subscriptions", "premium", "plus", "membership", "payments", "payment", "bill",
}


def merchant_key(name: str) -> str:
    s = _PREFIXES.sub("", name.strip())
    s = re.sub(r"\.(com|in|net|io|co|app|tv)\b", " ", s, flags=re.I)
    s = re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
    toks = s.split()
    while len(toks) > 1 and toks[-1] in _SUFFIX_WORDS:
        toks.pop()
    return " ".join(toks) or s


def _parse_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def build_events(rows: Iterable[dict]) -> list[Event]:
    """rows: {'key','source','account','msg_ts','events':[ExtractedEvent dict]}"""
    out: list[Event] = []
    for r in rows:
        msg_date = datetime.fromtimestamp(r["msg_ts"], tz=timezone.utc).date()
        for raw in r["events"]:
            ev = ExtractedEvent.model_validate(raw)
            if ev.event_type == EventType.not_relevant:
                continue
            name = (ev.merchant or ev.merchant_as_written or "").strip()
            if not name:
                continue
            d = _parse_date(ev.event_date) or msg_date
            if abs((d - msg_date).days) > 45:  # model misread a date; trust the message date
                d = msg_date
            out.append(Event(
                key=r["key"], source=r["source"], account=r["account"], date=d,
                event_type=ev.event_type, category=ev.category, merchant=name, merchant_key=merchant_key(name),
                amount=ev.amount if ev.amount and ev.amount > 0 else None,
                currency=(ev.currency or "").upper() or None, period=ev.billing_period,
                next_charge=_parse_date(ev.next_charge_date), payment_method=ev.payment_method,
                is_recurring=ev.is_recurring, confidence=max(0.0, min(1.0, ev.confidence)),
                evidence=(ev.evidence or "")[:150],
            ))
    return out


def _similar(a: str, b: str) -> bool:
    if a == b:
        return True
    ta, tb = a.split(), b.split()
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if long_[: len(short)] == short and not (len(short) == 1 and short[0] in _GENERIC_TOKENS) and len(" ".join(short)) >= 4:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.86


def merge_merchants(events: list[Event]) -> None:
    """Fold similar merchant keys together (in place)."""
    counts = Counter(e.merchant_key for e in events)
    canon: dict[str, str] = {}
    for k, _ in counts.most_common():
        target = next((c for c in canon.values() if _similar(k, c)), None)
        canon[k] = target or k
    for e in events:
        e.merchant_key = canon[e.merchant_key]


@dataclass
class _Charge:
    date: date
    amount: float
    currency: str | None
    sources: set[str]
    methods: set[str]


def dedupe_charges(events: list[Event]) -> list[_Charge]:
    charges: list[_Charge] = []
    for e in sorted((e for e in events if e.event_type in CHARGE_TYPES and e.amount), key=lambda e: e.date):
        src = "SMS" if e.source == "sms" else e.account
        for c in charges:
            if (abs((e.date - c.date).days) <= 3 and abs(e.amount - c.amount) <= 0.02 * max(e.amount, c.amount)
                    and (c.currency is None or e.currency is None or c.currency == e.currency)):
                c.sources.add(src)
                if e.payment_method:
                    c.methods.add(e.payment_method)
                break
        else:
            charges.append(_Charge(e.date, e.amount, e.currency, {src}, {e.payment_method} if e.payment_method else set()))
    return charges


def infer_cadence(dates: list[date]) -> tuple[BillingPeriod, bool]:
    """Returns (period, regular?) from charge dates."""
    if len(dates) < 2:
        return BillingPeriod.unknown, False
    gaps = [(b - a).days for a, b in zip(dates, dates[1:]) if (b - a).days > 0]
    if not gaps:
        return BillingPeriod.unknown, False
    med = statistics.median(gaps)
    for period, lo, hi in _CADENCE_BANDS:
        if lo <= med <= hi:
            # allow skipped cycles: a gap that is a near-multiple of the period counts as regular
            pdays = PERIOD_DAYS[period]
            ok = sum(1 for g in gaps if abs(g / pdays - round(g / pdays)) <= 0.2 and round(g / pdays) >= 1)
            return period, ok / len(gaps) >= 0.6
    return BillingPeriod.unknown, False


def analyze(events: list[Event], as_of: date, decisions: dict[str, dict] | None = None) -> list[Subscription]:
    decisions = decisions or {}
    merge_merchants(events)
    groups: dict[str, list[Event]] = defaultdict(list)
    for e in events:
        groups[e.merchant_key].append(e)

    subs: list[Subscription] = []
    for key, evs in groups.items():
        evs.sort(key=lambda e: e.date)
        display = Counter(e.merchant for e in evs).most_common(1)[0][0]
        category = Counter(e.category for e in evs).most_common(1)[0][0]
        charges = dedupe_charges(evs)
        charge_dates = [c.date for c in charges]
        inferred, regular = infer_cadence(charge_dates)
        stated = Counter(e.period for e in evs if e.period != BillingPeriod.unknown).most_common(1)
        cadence = stated[0][0] if stated else inferred
        amounts = [c.amount for c in charges]
        similar_amounts = bool(amounts) and max(amounts) <= 1.3 * min(amounts)

        explicit_reasons = []
        if any(e.event_type == EventType.mandate_setup for e in evs):
            explicit_reasons.append("autopay/mandate set up")
        if any(e.event_type == EventType.pre_debit_notice for e in evs):
            explicit_reasons.append("pre-debit notice")
        if any(e.event_type == EventType.renewal for e in evs):
            explicit_reasons.append("renewal message")
        if any(e.event_type in (EventType.trial_started, EventType.trial_ending) for e in evs):
            explicit_reasons.append("free trial")
        if any(e.event_type == EventType.subscription_confirmation for e in evs):
            explicit_reasons.append("subscription confirmation")
        if not explicit_reasons and any(e.is_recurring for e in evs):
            explicit_reasons.append("message says it recurs")
        explicit = bool(explicit_reasons)
        is_regular = len(charges) >= 2 and regular and similar_amounts

        reasons = list(explicit_reasons)
        if is_regular:
            reasons.insert(0, f"{len(charges)} charges, {cadence.value.replace('_', '-')}")
        elif len(charges) >= 2:
            reasons.append(f"{len(charges)} charges")

        if category in EXCLUDED_UNLESS_EXPLICIT and not explicit:
            continue
        possible = False
        if not explicit and not is_regular:
            if category == Category.subscription and charges:
                possible = True
            else:
                continue

        last = charges[-1] if charges else None
        notice_amt = next((e.amount for e in reversed(evs) if e.amount and e.event_type == EventType.pre_debit_notice), None)
        amount = last.amount if last else notice_amt or next((e.amount for e in reversed(evs) if e.amount), None)
        currency = (last.currency if last else None) or next((e.currency for e in reversed(evs) if e.currency), None)
        pdays = PERIOD_DAYS.get(cadence)

        future_dates = [e.next_charge for e in evs if e.next_charge and e.next_charge >= as_of]
        notice_dates = [e.date for e in evs if e.event_type == EventType.pre_debit_notice and e.date >= as_of]
        next_expected = min(future_dates + notice_dates) if (future_dates or notice_dates) else None
        if not next_expected and last and pdays:
            next_expected = last.date + timedelta(days=round(pdays))

        status = Status.active
        last_cancel = max((e.date for e in evs if e.event_type == EventType.cancellation), default=None)
        last_trial = max((e.date for e in evs if e.event_type in (EventType.trial_started, EventType.trial_ending)), default=None)
        if last_cancel and (not last or last_cancel >= last.date):
            status = Status.likely_cancelled
            reasons.append(f"cancellation message {last_cancel:%d %b %Y}")
        elif last_trial and (not last or last_trial >= last.date):
            status = Status.trial
        elif last and pdays and (as_of - last.date).days > 1.6 * pdays + 3:
            status = Status.likely_cancelled
            reasons.append(f"no charge since {last.date:%d %b %Y}")

        d = decisions.get(key)
        if d and d["decision"] == "cancelled" and last:
            decided = datetime.fromtimestamp(d["decided_at"], tz=timezone.utc).date()
            if last.date > decided:
                status = Status.charged_after_cancel

        monthly = round(amount * 30.44 / pdays, 2) if amount and pdays else None
        conf = max((e.confidence for e in evs), default=0.5)
        if is_regular:
            conf = min(1.0, conf + 0.1)
        sources = set().union(*(c.sources for c in charges)) if charges else {
            "SMS" if e.source == "sms" else e.account for e in evs}
        methods = set().union(*(c.methods for c in charges)) if charges else {e.payment_method for e in evs if e.payment_method}
        evidence = []
        for e in reversed(evs):
            if e.evidence and e.evidence not in evidence:
                evidence.append(e.evidence)
            if len(evidence) == 2:
                break
        subs.append(Subscription(
            merchant=display, merchant_key=key, status=status, category=category, cadence=cadence,
            amount=amount, currency=currency, monthly_equiv=monthly,
            last_charge=last.date if last else None, next_expected=next_expected,
            charge_count=len(charges), sources=sources, payment_methods=methods,
            confidence=round(conf, 2), reasons=reasons, evidence=evidence, is_possible=possible,
        ))

    order = {Status.charged_after_cancel: 0, Status.active: 1, Status.trial: 2, Status.likely_cancelled: 3}
    subs.sort(key=lambda s: (s.is_possible, order[s.status], -(s.monthly_equiv or 0), s.merchant.lower()))
    return subs
