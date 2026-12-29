"""Сверка живой зоны (AXFR) с ConfigMap: diff, merge, нормализация."""

from __future__ import annotations

from app import live_zone as lz

ZONE = "example.com"

CM = """\
$ORIGIN example.com.
$TTL 300
@ IN SOA ns1.example.com. hostmaster.example.com. (
  2026122901 ; serial
  7200 ; refresh
  3600 ; retry
  1209600 ; expire
  300 ; minimum
)
@ IN NS ns1.example.com.
@ IN A 1.2.3.4
www IN A 5.6.7.8
"""

LIVE = """\
example.com. 300 IN SOA ns1.example.com. hostmaster.example.com. 2026122905 7200 3600 1209600 300
example.com. 300 IN NS ns1.example.com.
example.com. 300 IN A 1.2.3.4
www.example.com. 300 IN A 5.6.7.8
api.example.com. 300 IN A 9.9.9.9
_acme-challenge.example.com. 60 IN TXT "token"
"""


def test_diff_finds_missing_and_skips_acme() -> None:
    drift = lz.diff_records(ZONE, CM, LIVE)
    assert [r["name"] for r in drift["missing"]] == ["api"]
    assert drift["extra"] == []


def test_diff_reports_extra() -> None:
    drift = lz.diff_records(ZONE, LIVE, CM)
    names = {r["name"] for r in drift["extra"]}
    assert "api" in names
    assert all("_acme-challenge" not in n for n in names)


def test_merge_adds_records() -> None:
    drift = lz.diff_records(ZONE, CM, LIVE)
    merged = lz.merge_records(ZONE, CM, drift["missing"])
    assert "api IN A 9.9.9.9" in merged
    assert "www IN A 5.6.7.8" in merged


def test_normalized_checksum_ignores_serial_and_order() -> None:
    bumped = CM.replace("2026122901", "2026122999")
    assert lz.normalized_checksum(ZONE, CM) == lz.normalized_checksum(ZONE, bumped)
    assert lz.normalized_checksum(ZONE, CM) != lz.normalized_checksum(ZONE, LIVE)


def test_zone_to_text_strips_dnssec() -> None:
    import dns.zone

    zone = dns.zone.from_text(CM, origin="example.com.", relativize=False)
    text = lz.zone_to_text(zone)
    assert "RRSIG" not in text
    assert "NSEC" not in text
    assert "www.example.com. 300 IN A 5.6.7.8" in text
