from datetime import date

from killsubs.analyze import analyze, build_events, infer_cadence, merchant_key
from killsubs.models import BillingPeriod, Status
from helpers import ev, row


def test_merchant_key_normalization():
    assert merchant_key("NETFLIX.COM") == merchant_key("Netflix") == "netflix"
    assert merchant_key("GOOGLE *YouTube Premium") == "youtube"
    assert merchant_key("Spotify India Pvt Ltd") == "spotify"


def test_cadence():
    assert infer_cadence([date(2026, 1, 5), date(2026, 2, 5), date(2026, 3, 5)]) == (BillingPeriod.monthly, True)
    # skipped month still regular
    assert infer_cadence([date(2026, 1, 5), date(2026, 2, 5), date(2026, 4, 5), date(2026, 5, 5)])[1]
    assert infer_cadence([date(2026, 1, 5)]) == (BillingPeriod.unknown, False)


def test_monthly_from_sms_and_email_deduped():
    rows = [
        row("s1", "2026-09-05", [ev(merchant="NETFLIX", amount=649)]),
        row("g1", "2026-09-05", [ev(merchant="Netflix", amount=649, event_type="renewal")], "gmail", "a@gmail.com"),
        row("s2", "2026-10-05", [ev(merchant="NETFLIX.COM", amount=649)]),
        row("s3", "2026-11-05", [ev(merchant="Netflix", amount=649)]),
    ]
    subs = analyze(build_events(rows), as_of=date(2026, 11, 20))
    assert len(subs) == 1
    s = subs[0]
    assert s.charge_count == 3 and s.cadence == BillingPeriod.monthly and s.status == Status.active
    assert s.sources == {"SMS", "a@gmail.com"}
    assert s.next_expected == date(2026, 12, 5)
    assert s.monthly_equiv == 649


def test_single_unlabelled_charge_is_only_possible():
    subs = analyze(build_events([row("s1", "2026-11-01", [ev(merchant="Canva", amount=499)])]), date(2026, 11, 5))
    assert len(subs) == 1 and subs[0].is_possible


def test_one_off_shopping_dropped():
    rows = [row("s1", "2026-11-01", [ev(merchant="Swiggy", amount=320, category="shopping", event_type="one_time_purchase")]),
            row("s2", "2026-11-09", [ev(merchant="Swiggy", amount=410, category="shopping", event_type="one_time_purchase")])]
    assert analyze(build_events(rows), date(2026, 11, 10)) == []


def test_pre_debit_notice_alone_is_subscription_with_next_date():
    rows = [row("s1", "2026-12-01", [ev(merchant="Spotify", amount=119, event_type="pre_debit_notice",
                                         next_charge_date="2026-12-05", is_recurring=True)])]
    s = analyze(build_events(rows), date(2026, 12, 2))[0]
    assert not s.is_possible and s.next_expected == date(2026, 12, 5) and s.amount == 119


def test_overdue_becomes_likely_cancelled():
    rows = [row(f"s{i}", d, [ev(merchant="Hotstar", amount=299)]) for i, d in
            enumerate(["2026-03-01", "2026-04-01", "2026-05-01"])]
    s = analyze(build_events(rows), date(2026, 11, 1))[0]
    assert s.status == Status.likely_cancelled


def test_cancellation_message():
    rows = [row("s1", "2026-10-01", [ev(merchant="Audible", amount=199, is_recurring=True)]),
            row("s2", "2026-10-10", [ev(merchant="Audible", event_type="cancellation")])]
    assert analyze(build_events(rows), date(2026, 10, 15))[0].status == Status.likely_cancelled


def test_charged_after_cancel():
    rows = [row("s1", "2026-10-01", [ev(merchant="Audible", amount=199, is_recurring=True)]),
            row("s2", "2026-11-01", [ev(merchant="Audible", amount=199, is_recurring=True)])]
    decided = int(__import__("datetime").datetime(2026, 10, 15).timestamp())
    subs = analyze(build_events(rows), date(2026, 11, 2), {"audible": {"decision": "cancelled", "decided_at": decided}})
    assert subs[0].status == Status.charged_after_cancel


def test_trial():
    rows = [row("g1", "2026-11-28", [ev(merchant="Canva Pro", event_type="trial_started", next_charge_date="2026-12-28")],
                "gmail", "a@gmail.com")]
    s = analyze(build_events(rows), date(2026, 12, 1))[0]
    assert s.status == Status.trial and s.next_expected == date(2026, 12, 28)
