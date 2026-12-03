"""Remove secrets and identifiers before text leaves the machine or is stored.

Masks:
  * OTPs / verification codes                -> [OTP]
  * card / account / phone numbers (>=8 digits) -> XX1234 (last 4 kept so cards can be told apart)
  * personal email addresses                 -> [email]@domain
  * URLs                                     -> [link:domain]  (drops tracking/unsubscribe tokens)
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

_OTP_CTX = re.compile(
    r"(?i)(\b(?:otp|one[- ]time password|verification code|security code|passcode|auth(?:entication)? code|code)\b"
    r"[^0-9\n]{0,25})(\d{4,8})\b"
)
_OTP_CTX_REV = re.compile(
    r"(?i)\b(\d{4,8})(\s*(?:is|as)\s+(?:your|the)\s+(?:otp|one[- ]time password|verification code|code)\b)"
)
_URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"')\]]+")
_EMAIL = re.compile(r"(?i)\b([a-z0-9._%+-]+)@([a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})\b")
# digit runs (optionally separated by single spaces/dashes) of length >= 8 that are not amounts (no , or .)
_LONGNUM = re.compile(r"(?<![\d.,])(\d(?:[ -]?\d){7,})(?![\d,]|\.\d)")
_PERSONAL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com",
    "live.com", "icloud.com", "me.com", "rediffmail.com", "proton.me", "protonmail.com", "aol.com",
}


def _mask_num(m: re.Match) -> str:
    digits = re.sub(r"\D", "", m.group(1))
    return "XX" + digits[-4:]


def _mask_url(m: re.Match) -> str:
    u = m.group(0)
    if not u.lower().startswith("http"):
        u = "http://" + u
    try:
        host = urlparse(u).hostname or "link"
    except ValueError:
        host = "link"
    return f"[link:{host}]"


def _mask_email(m: re.Match) -> str:
    local, domain = m.group(1), m.group(2).lower()
    if domain in _PERSONAL_DOMAINS:
        return f"[email]@{domain}"
    # keep role addresses like no-reply@netflix.com: they identify the merchant
    if re.search(r"\d{5,}", local) or "." in local and len(local) > 20:
        return f"[email]@{domain}"
    return m.group(0)


def redact(text: str) -> str:
    if not text:
        return ""
    t = _URL.sub(_mask_url, text)
    t = _EMAIL.sub(_mask_email, t)
    t = _OTP_CTX.sub(lambda m: m.group(1) + "[OTP]", t)
    t = _OTP_CTX_REV.sub(lambda m: "[OTP]" + m.group(2), t)
    t = _LONGNUM.sub(_mask_num, t)
    return t
