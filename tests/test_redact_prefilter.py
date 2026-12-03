from killsubs.prefilter import is_candidate
from killsubs.redact import redact


def test_redacts_otp_both_orders():
    assert "482913" not in redact("Your OTP is 482913 for txn of Rs 199")
    assert "482913" not in redact("482913 is your verification code")
    assert "[OTP]" in redact("Use code: 9911 to login")


def test_masks_card_account_phone_keeps_last4():
    out = redact("Card 4111 1111 1111 1234 debited. A/c 123456789012. Call 9876543210")
    assert "4111" not in out and "XX1234" in out
    assert "XX9012" in out and "XX3210" in out


def test_keeps_amounts_and_dates():
    out = redact("Rs. 1,49,999.00 debited on 03-12-2026, INR 199.00, USD 15.49, Rs 10000")
    assert "1,49,999.00" in out and "199.00" in out and "15.49" in out and "10000" in out


def test_urls_reduced_to_domain():
    out = redact("Manage: https://www.netflix.com/account?token=SECRET123&u=me")
    assert "SECRET123" not in out and "[link:www.netflix.com]" in out


def test_personal_email_masked_merchant_email_kept():
    out = redact("Sent to john.doe@gmail.com from no-reply@netflix.com")
    assert "john.doe" not in out and "no-reply@netflix.com" in out


def test_upi_vpa_merchant_kept_phone_masked():
    out = redact("paid to netflix@icici; from 9876543210@ybl")
    assert "netflix@icici" in out and "9876543210" not in out


# ---- prefilter
def test_bank_debit_sms_is_candidate():
    assert is_candidate("", "Rs.199.00 debited from A/c XX1234 on 03-Dec-26 to NETFLIX. UPI Ref 1234")


def test_pre_debit_notice_is_candidate():
    assert is_candidate("", "Your SI/e-mandate of INR 149 for SPOTIFY will be debited on 05/12/2026")


def test_trial_without_amount_is_candidate():
    assert is_candidate("Your free trial has started", "Welcome to Canva Pro. Your free trial ends on Dec 10.")


def test_otp_only_rejected():
    assert not is_candidate("", "OTP for transaction of Rs 499 at AMAZON is 123456. Do not share.")


def test_promo_rejected():
    assert not is_candidate("Big sale!", "Flat 50% off on all plans, use code SAVE50. Shop now!")


def test_salary_credit_rejected():
    assert not is_candidate("", "INR 85,000.00 credited to your A/c XX1234 by NEFT")


def test_refund_kept():
    assert is_candidate("", "Refund of Rs 199 credited to your card XX1234")


def test_random_newsletter_rejected():
    assert not is_candidate("This week in tech", "Ten stories you missed about AI and phones")
