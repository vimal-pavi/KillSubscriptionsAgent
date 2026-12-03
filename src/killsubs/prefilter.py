"""Cheap local filter: keep only messages that might describe money leaving you or a subscription.

The goal is high recall at low cost; Claude does the precise classification afterwards.
"""
from __future__ import annotations

import re

_CURRENCY = r"(?:₹|rs\.?|inr|usd|us\$|\$|€|eur|£|gbp|aed|sgd|cad|aud)"
_AMOUNT = re.compile(
    rf"(?i)(?:{_CURRENCY}\s?\d[\d,]*(?:\.\d{{1,2}})?|\d[\d,]*(?:\.\d{{1,2}})?\s?{_CURRENCY}(?![a-z]))"
)
_MONEY_VERB = re.compile(
    r"(?i)\b(debited|debit|charged|charge|paid|payment|spent|deducted|billed|bill|invoice|receipt|"
    r"purchase|purchased|transaction|txn|sent|auto[- ]?debit|withdrawn|renewed|renewal|order)\b"
)
_STRONG_SUB = re.compile(
    r"(?i)(subscription|subscribed|auto[- ]?renew|autorenew|renews? on|will renew|renewal|auto[- ]?pay|"
    r"e-?mandate|upi ?autopay|mandate|standing instruction|si (?:set|registered)|recurring|membership|"
    r"free trial|trial (?:ends|ending|period|started)|your plan|billing period|next billing|next payment|"
    r"will be (?:debited|charged)|pre[- ]?debit|premium plan|pro plan|monthly plan|annual plan|yearly plan|"
    r"cancel(?:led|lation)? (?:your )?(?:subscription|plan|membership))"
)
_OTP = re.compile(r"(?i)\b(otp|one[- ]time password|verification code)\b")
_PROMO = re.compile(
    r"(?i)(\d+% off|flat \d+|cashback offer|use code|coupon|limited time|sale ends|shop now|apply now|"
    r"pre[- ]?approved|credit limit (?:increase|enhance)|loan offer|instant loan|you have won|congratulations)"
)
_CREDIT_ONLY = re.compile(r"(?i)\b(credited|received|deposited)\b")
_REFUND = re.compile(r"(?i)\b(refund|refunded|reversal|reversed)\b")


def is_candidate(subject: str, body: str) -> bool:
    text = f"{subject}\n{body}"
    if _OTP.search(text) and not _STRONG_SUB.search(text):
        # OTPs are for a purchase *attempt*; the real debit alert follows separately.
        return False
    strong = bool(_STRONG_SUB.search(text))
    amount = bool(_AMOUNT.search(text))
    verb = bool(_MONEY_VERB.search(text))
    if _PROMO.search(text) and not (verb and amount) and not strong:
        return False
    if amount and _CREDIT_ONLY.search(text) and not verb and not _REFUND.search(text) and not strong:
        return False
    if strong:
        return True
    return amount and (verb or bool(_REFUND.search(text)))
