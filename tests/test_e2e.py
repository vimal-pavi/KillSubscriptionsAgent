"""End-to-end: fake Gmail + real SMS import + stub extractor -> report."""
import json
from datetime import datetime, timedelta, timezone

from killsubs.crypto import SecretBox
from killsubs.db import DB
from killsubs.extract import ExtractionFailed, extract_all
from killsubs.models import ExtractedEvent, RawMessage
from killsubs.scan import Scanner
from killsubs.sources.gmail import GmailAuthError, build_query
from killsubs.sources.sms import parse_backup

NOW = datetime.now(timezone.utc)


def days_ago(n):
    return NOW - timedelta(days=n)


EMAILS = {
    "m1": ("Netflix <info@account.netflix.com>", "Your Netflix membership has been renewed",
           "Hi, your monthly plan renewed. Amount charged: ₹649.00. Next billing date soon.", 40),
    "m2": ("Netflix <info@account.netflix.com>", "Your Netflix membership has been renewed",
           "Hi, your monthly plan renewed. Amount charged: ₹649.00.", 10),
    "m3": ("Swiggy <noreply@swiggy.in>", "Your order is delivered", "Order total Rs 320 paid via UPI", 5),
    "m4": ("Newsletter <news@x.com>", "Weekly digest", "Ten stories about phones", 3),
}


class FakeReader:
    instances = []

    def __init__(self, account, token_json, on_token_refresh=None):
        self.account = account
        self.fetched = []
        FakeReader.instances.append(self)
        if json.loads(token_json).get("bad"):
            self.bad = True
        else:
            self.bad = False

    def list_ids(self, q, cancel=None):
        if self.bad:
            raise GmailAuthError("invalid_grant")
        assert "after:" in q and "-category:promotions" in q
        return list(EMAILS)

    def fetch(self, ids, cancel=None, progress=None):
        for i in ids:
            self.fetched.append(i)
            s, subj, body, ago = EMAILS[i]
            yield RawMessage("gmail", self.account, i, days_ago(ago), s, subj, body)


class StubExtractor:
    def __init__(self):
        self.seen = []
        self.usage = {"input_tokens": 1000, "output_tokens": 100, "requests": 1}

    def extract(self, msgs):
        self.seen += [m.key for m in msgs]
        out = []
        for i, m in enumerate(msgs):
            t = (m.subject + " " + m.body).lower()
            base = dict(message_index=i, category="subscription", merchant_as_written=None, currency="INR",
                        event_date=m.date.date().isoformat(), next_charge_date=None, payment_method=None,
                        confidence=0.9, evidence=m.body[:60], billing_period="unknown", is_recurring=False)
            if "netflix" in t:
                out.append(ExtractedEvent(**{**base, "event_type": "renewal", "merchant": "Netflix", "amount": 649,
                                              "billing_period": "monthly", "is_recurring": True}))
            elif "spotify" in t:
                out.append(ExtractedEvent(**{**base, "event_type": "pre_debit_notice", "merchant": "Spotify",
                                              "amount": 119, "is_recurring": True}))
            elif "swiggy" in t:
                out.append(ExtractedEvent(**{**base, "event_type": "one_time_purchase", "category": "shopping",
                                              "merchant": "Swiggy", "amount": 320}))
            else:
                out.append(ExtractedEvent(**{**base, "event_type": "not_relevant", "merchant": None, "amount": None}))
        return out


def sms_xml(tmp_path):
    def ms(n):
        return int(days_ago(n).timestamp() * 1000)
    xml = f"""<?xml version='1.0'?><smses count="3">
<sms address="VM-HDFCBK" date="{ms(10)}" type="1" body="Rs.649.00 debited from card XX1234 to NETFLIX on date. Not you? call" />
<sms address="JD-AXISBK" date="{ms(1)}" type="1" body="E-mandate: INR 119 for SPOTIFY will be debited from card XX9876" />
<sms address="+919999999999" date="{ms(2)}" type="1" body="sent you Rs 100 debited lol" />
</smses>"""
    p = tmp_path / "s.xml"
    p.write_text(xml)
    return p


def test_full_scan(tmp_path):
    db = DB(tmp_path / "k.db")
    box = SecretBox(SecretBox.new_key())
    db.upsert_account("a@gmail.com", box.encrypt(json.dumps({"refresh_token": "x"})))
    db.upsert_account("b@gmail.com", box.encrypt(json.dumps({"bad": True})))
    rows, _ = parse_backup(sms_xml(tmp_path))
    db.insert_sms(rows)
    ext = StubExtractor()
    sc = Scanner(db, box, ext, ["primary", "updates"], reader_factory=FakeReader, model="claude-opus-5-5")

    res = sc.run("90d")
    rep = res.report
    text = rep.summary + "\n".join(t for _, _, t in rep.cards)
    assert "Netflix" in text and "Spotify" in text and "Swiggy" not in text
    assert any("b@gmail.com" in w and "/connect" in w for w in res.warnings)
    assert db.list_accounts()[1]["status"] == "needs_reconnect"
    # newsletter filtered locally, never sent to Claude
    assert not any(k.endswith(":m4") for k in ext.seen)
    # netflix: 2 emails + 1 SMS on the same day -> 2 charges, not 3
    netflix = next(t for _, _, t in rep.cards if "Netflix" in t)
    assert "2 charges" in netflix and "SMS" in netflix and "a@gmail.com" in netflix
    assert res.stats.est_cost_usd > 0

    # re-scan: everything cached, no new Claude calls, no re-fetch
    ext.seen.clear()
    FakeReader.instances.clear()
    res2 = sc.run("90d")
    assert ext.seen == [] and FakeReader.instances[0].fetched == []
    assert len(res2.report.cards) == len(rep.cards)

    # decisions persist; keep hides item from default report
    nid = next(sid for sid, k, t in rep.cards if "Netflix" in t)
    key = json.loads(db.get_meta("id_map"))[nid][0]
    db.set_decision(key, "Netflix", "keep")
    rep3 = sc.current_report("90d", [])
    assert not any("Netflix" in t for _, _, t in rep3.cards)
    assert any("Netflix" in t for _, _, t in sc.current_report("90d", [], show_all=True).cards)


def test_no_sources_warns(tmp_path):
    db = DB(tmp_path / "k.db")
    sc = Scanner(db, SecretBox(SecretBox.new_key()), StubExtractor(), ["primary"], reader_factory=FakeReader)
    res = sc.run("7d")
    assert any("/connect" in w for w in res.warnings) and any("SMS" in w for w in res.warnings)
    assert "No active subscriptions" in res.report.summary


def test_extract_splits_failing_batches():
    calls = []

    class Flaky:
        def extract(self, msgs):
            calls.append(len(msgs))
            if any("poison" in m.body for m in msgs):
                raise ExtractionFailed("boom")
            return StubExtractor().extract(msgs)

    msgs = [RawMessage("sms", "sms", str(i), NOW, "X", "", "poison" if i == 3 else "netflix Rs 1 charged")
            for i in range(8)]
    res = extract_all(Flaky(), msgs, batch_size=8, workers=1)
    assert len(res) == 8
    failed = [r for r in res if r.events is None]
    assert len(failed) == 1 and failed[0].msg.msg_id == "3"


def test_gmail_query_categories():
    q = build_query(1700000000, ["primary"])
    assert "category:primary" in q and "-category:updates" in q
    q = build_query(1700000000, ["primary", "updates"])
    assert "-category:updates" not in q and "-category:social" in q
