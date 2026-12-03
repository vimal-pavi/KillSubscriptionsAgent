"""Core data types."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field


@dataclass
class RawMessage:
    source: Literal["gmail", "sms"]
    account: str          # gmail address, or "sms"
    msg_id: str
    date: datetime        # timezone-aware UTC
    sender: str
    subject: str
    body: str             # plain text

    @property
    def key(self) -> str:
        return f"{self.source}:{self.account}:{self.msg_id}"


class EventType(str, Enum):
    charge = "charge"                                  # money actually taken
    renewal = "renewal"                                # subscription renewed (usually with a charge)
    pre_debit_notice = "pre_debit_notice"              # "X will be debited on <date>" (e-mandate)
    mandate_setup = "mandate_setup"                    # autopay / UPI AutoPay / standing instruction created
    subscription_confirmation = "subscription_confirmation"
    trial_started = "trial_started"
    trial_ending = "trial_ending"
    cancellation = "cancellation"
    refund = "refund"
    failed_payment = "failed_payment"
    one_time_purchase = "one_time_purchase"
    not_relevant = "not_relevant"


class BillingPeriod(str, Enum):
    daily = "daily"
    weekly = "weekly"
    monthly = "monthly"
    quarterly = "quarterly"
    half_yearly = "half_yearly"
    yearly = "yearly"
    unknown = "unknown"


class Category(str, Enum):
    subscription = "subscription"          # apps, streaming, SaaS, memberships, cloud storage, news...
    utility_bill = "utility_bill"          # phone, internet, electricity, gas, DTH
    loan_emi = "loan_emi"
    investment = "investment"              # SIPs, recurring deposits
    insurance = "insurance"
    credit_card_bill = "credit_card_bill"
    transfer = "transfer"                  # person-to-person, rent, wallet top-up
    shopping = "shopping"                  # one-off goods/food/travel
    other = "other"


class ExtractedEvent(BaseModel):
    """What Claude returns per message. Strict schema."""
    message_index: int = Field(description="Index of the message in the batch, as given in <message index=...>")
    event_type: EventType
    category: Category
    merchant: Optional[str] = Field(description="Canonical brand of the service being paid for, e.g. 'Netflix', 'Spotify', 'Google One'. Null if unknown.")
    merchant_as_written: Optional[str] = Field(description="Merchant text exactly as it appears, e.g. 'NETFLIX.COM' or 'GOOGLE *YouTube'")
    amount: Optional[float]
    currency: Optional[str] = Field(description="ISO 4217 code, e.g. INR, USD")
    event_date: Optional[str] = Field(description="YYYY-MM-DD date of the charge/event; null to use message date")
    billing_period: BillingPeriod
    next_charge_date: Optional[str] = Field(description="YYYY-MM-DD if stated")
    payment_method: Optional[str] = Field(description="e.g. 'HDFC card XX1234', 'UPI', 'Google Play'. Never more than last 4 digits.")
    is_recurring: bool = Field(description="True only if the text says or clearly implies a recurring/auto-renewing payment")
    confidence: float = Field(description="0..1")
    evidence: str = Field(description="One short phrase quoted from the message that justifies the classification (<=150 chars)")


class ExtractionBatch(BaseModel):
    events: list[ExtractedEvent]


@dataclass
class Event:
    key: str
    source: str
    account: str
    date: date
    event_type: EventType
    category: Category
    merchant: str               # normalized display name
    merchant_key: str           # grouping key
    amount: float | None
    currency: str | None
    period: BillingPeriod
    next_charge: date | None
    payment_method: str | None
    is_recurring: bool
    confidence: float
    evidence: str


class Status(str, Enum):
    active = "active"
    trial = "trial"
    likely_cancelled = "likely_cancelled"
    charged_after_cancel = "charged_after_cancel"


@dataclass
class Subscription:
    merchant: str
    merchant_key: str
    status: Status
    category: Category
    cadence: BillingPeriod
    amount: float | None
    currency: str | None
    monthly_equiv: float | None
    last_charge: date | None
    next_expected: date | None
    charge_count: int
    sources: set[str]
    payment_methods: set[str]
    confidence: float
    reasons: list[str]
    evidence: list[str] = field(default_factory=list)
    is_possible: bool = False   # weak signal; shown only in "/subs all"
