from datetime import datetime, timezone


def ev(**kw):
    base = dict(message_index=0, event_type="charge", category="subscription", merchant=None,
                merchant_as_written=None, amount=None, currency="INR", event_date=None,
                billing_period="unknown", next_charge_date=None, payment_method=None,
                is_recurring=False, confidence=0.9, evidence="x")
    base.update(kw)
    return base


def row(key, d, events, source="sms", account="sms"):
    ts = int(datetime.fromisoformat(d).replace(tzinfo=timezone.utc).timestamp())
    return {"key": key, "source": source, "account": account, "msg_ts": ts, "events": events}
