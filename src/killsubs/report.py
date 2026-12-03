"""Format subscriptions for Telegram (HTML parse mode, <=4096 chars per message)."""
from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from html import escape

from .analyze import SECONDARY_CATEGORIES
from .models import Status, Subscription

MAX_MSG = 3900
_SYM = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}
_STATUS = {
    Status.active: "🟢 active",
    Status.trial: "🧪 free trial",
    Status.likely_cancelled: "⚪ probably stopped",
    Status.charged_after_cancel: "⚠️ CHARGED AFTER YOU CANCELLED",
}
DECISION_LABEL = {"keep": "✅ Keep", "will_cancel": "🗓 Will cancel", "cancelled": "❌ Cancelled", "not_sub": "🚫 Not a sub"}


def money(amount: float | None, cur: str | None) -> str:
    if amount is None:
        return "amount unknown"
    s = _SYM.get(cur or "", (cur + " ") if cur else "")
    txt = f"{amount:,.2f}".rstrip("0").rstrip(".")
    return f"{s}{txt}"


def short_id(merchant_key: str) -> str:
    return hashlib.sha256(merchant_key.encode()).hexdigest()[:12]


def _d(x: date | None) -> str:
    return x.strftime("%d %b %Y") if x else "?"


def card(s: Subscription, decision: str | None = None) -> str:
    per = s.cadence.value.replace("_", "-") if s.cadence.value != "unknown" else "period unknown"
    lines = [f"<b>{escape(s.merchant)}</b> — {money(s.amount, s.currency)} / {per}"]
    st = _STATUS[s.status]
    bits = [st]
    if s.last_charge:
        bits.append(f"last charged {_d(s.last_charge)}")
    if s.next_expected and s.status != Status.likely_cancelled:
        bits.append(f"next ~{_d(s.next_expected)}")
    lines.append(" · ".join(bits))
    if s.reasons:
        lines.append("Why: " + escape("; ".join(s.reasons)))
    meta = []
    if s.payment_methods:
        meta.append("Paid via " + escape(", ".join(sorted(s.payment_methods))[:80]))
    meta.append("Seen in " + escape(", ".join(sorted(s.sources))[:120]))
    lines.append(" · ".join(meta))
    if s.evidence:
        lines.append(f"<i>“{escape(s.evidence[0])}”</i>")
    if decision:
        lines.append(f"Your choice: {DECISION_LABEL.get(decision, decision)}")
    return "\n".join(lines)


@dataclass
class Report:
    summary: str
    cards: list[tuple[str, str, str]] = field(default_factory=list)   # (short_id, merchant_key, text)
    extra: list[str] = field(default_factory=list)                     # plain messages, no buttons
    id_map: dict[str, list[str]] = field(default_factory=dict)          # short_id -> [merchant_key, merchant]


def build_report(subs: list[Subscription], decisions: dict[str, dict], header: str,
                 warnings: list[str], show_all: bool = False) -> Report:
    main, secondary, possible, hidden = [], [], [], 0
    for s in subs:
        dec = decisions.get(s.merchant_key, {}).get("decision") if decisions.get(s.merchant_key) else None
        if dec in ("keep", "not_sub") and not show_all and s.status != Status.charged_after_cancel:
            hidden += 1
            continue
        if s.is_possible:
            possible.append(s)
        elif s.category in SECONDARY_CATEGORIES:
            secondary.append(s)
        else:
            main.append(s)

    active = [s for s in main if s.status in (Status.active, Status.trial, Status.charged_after_cancel)]
    totals: dict[str, float] = defaultdict(float)
    for s in active:
        if s.monthly_equiv and s.currency:
            totals[s.currency] += s.monthly_equiv
    lines = [header]
    if active:
        tot = " + ".join(money(v, c) for c, v in sorted(totals.items())) or "?"
        lines.append(f"\n<b>{len(active)} active subscription{'s' if len(active) != 1 else ''}</b> ≈ {tot} / month")
    else:
        lines.append("\nNo active subscriptions found in this window.")
    bad = [s for s in main if s.status == Status.charged_after_cancel]
    if bad:
        lines.append(f"⚠️ {len(bad)} charged again after you marked them cancelled: "
                     + escape(", ".join(s.merchant for s in bad)))
    stopped = [s for s in main if s.status == Status.likely_cancelled]
    if stopped:
        lines.append(f"⚪ {len(stopped)} look already stopped.")
    if secondary:
        lines.append(f"🏦 {len(secondary)} other recurring debits (EMI / SIP / insurance / card bills) are listed separately.")
    if possible and not show_all:
        lines.append(f"❔ {len(possible)} one-off charges might be subscriptions: send /subs all to see them.")
    if hidden:
        lines.append(f"🙈 {hidden} hidden because you marked them Keep or Not a sub (/subs all shows them).")
    for w in warnings:
        lines.append("❗ " + escape(w))
    lines.append("\nTap a button under each one. Cancelling is up to you; I'll warn you if a cancelled one charges again.")

    rep = Report(summary="\n".join(lines))
    shown = main + (possible if show_all else [])
    for s in shown:
        sid = short_id(s.merchant_key)
        rep.id_map[sid] = [s.merchant_key, s.merchant]
        dec = decisions.get(s.merchant_key, {}).get("decision") if decisions.get(s.merchant_key) else None
        text = ("❔ <i>possible</i>\n" if s.is_possible else "") + card(s, dec)
        rep.cards.append((sid, s.merchant_key, text))
    if secondary:
        rep.extra += paginate(["🏦 <b>Other recurring debits</b> (not subscriptions, listed for completeness)"]
                              + [card(s) for s in secondary])
    return rep


def paginate(blocks: list[str], limit: int = MAX_MSG) -> list[str]:
    pages, cur = [], ""
    for b in blocks:
        b = b[:limit]
        if cur and len(cur) + len(b) + 2 > limit:
            pages.append(cur)
            cur = ""
        cur = f"{cur}\n\n{b}" if cur else b
    if cur:
        pages.append(cur)
    return pages
