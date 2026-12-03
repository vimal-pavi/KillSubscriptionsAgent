import gzip
import zipfile

import pytest

from killsubs.sources.sms import SmsImportError, parse_backup

XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<smses count="5">
  <sms protocol="0" address="VM-HDFCBK" date="1764720000000" type="1" body="Rs.199.00 debited from A/c XX1234 to NETFLIX on 03-12-25. Not you? Call 18002586161" />
  <sms protocol="0" address="+919876543210" date="1764720001000" type="1" body="hey paid you Rs 500 for dinner" />
  <sms protocol="0" address="AD-ICICIB" date="1764720002000" type="1" body="OTP 123456 for Rs 999 at AMAZON" />
  <sms protocol="0" address="VK-SPOTFY" date="1764720003000" type="2" body="sent message Rs 119 subscription" />
  <sms protocol="0" address="JD-AXISBK" date="1764720004000" type="1" body="E-mandate: INR 149 for SPOTIFY will be debited on 05/12/2025 from card XX9876" />
  <mms date="1" />
</smses>
"""


def test_parse_keeps_only_financial_inbox(tmp_path):
    p = tmp_path / "sms.xml"
    p.write_text(XML)
    rows, st = parse_backup(p)
    assert st.total == 5 and st.inbox == 4
    senders = [r[2] for r in rows]
    assert senders == ["VM-HDFCBK", "JD-AXISBK"]
    assert "18002586161" not in rows[0][3]  # long numbers redacted
    assert rows[0][1] == 1764720000


def test_zip_and_gzip(tmp_path):
    z = tmp_path / "b.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("sms-2025.xml", XML)
    assert len(parse_backup(z)[0]) == 2
    g = tmp_path / "b.xml.gz"
    g.write_bytes(gzip.compress(XML.encode()))
    assert len(parse_backup(g)[0]) == 2


def test_xxe_rejected(tmp_path):
    p = tmp_path / "evil.xml"
    p.write_text('<?xml version="1.0"?><!DOCTYPE smses [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
                 '<smses><sms address="A" date="1" type="1" body="&x;"/></smses>')
    with pytest.raises(SmsImportError):
        parse_backup(p)


def test_wrong_file(tmp_path):
    p = tmp_path / "x.xml"
    p.write_text("<html><body>hi</body></html>")
    with pytest.raises(SmsImportError):
        parse_backup(p)
    p.write_text("not xml at all")
    with pytest.raises(SmsImportError):
        parse_backup(p)
