"""Regression tests for security and correctness invariant counterexamples.

Covers:
- xlsx_sandbox formula smuggling, _xlfn.* support, ZIP compression & bounded decompression, runner method freeze
- exports._criterion formula-quote injection escaping
- accounts.google_sign_up may_link forwarding & google.owns_address missing hd safety
- billing._SUB_STATUS_RANK coverage across all subscription statuses
- oauth NAT64 & IPv4-mapped IPv6 SSRF blocking, verify() token-grant scope intersection, bounded _counted
- mcp_server Free-tier quota check prior to search_passages embedding
- weekly_reply._header_targets recipient domain enforcement
- weekly_actions.perform used_at check before unsubscribing
- mail_in per-envelope count refund & UTC day-rollover pruning; app.py raw .html/.htm FileResponse block
- schema.sql pg_sleep_*/pg_*_size revocations and overlapping_bank_lines cross-document join
- payments.quoted_amounts & exports._label_amounts 4+ digit FX amounts
- exports._net_used signed negative refund preservation and agreement with _amount_exceptions
- statements.month_of year bounds and collision-free case-insensitive line disambiguation
- weekly._row colspan calculation
- corrections.money_decimal numeric(14,2) rounding bounds & cross-kind entity selector fallback
- charts._validate_args case-insensitive collision checks, _build_wide truncation, _build_tiles non-money currency
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import inspect
import io
import ipaddress
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from classeur import (
    accounts,
    billing,
    charts,
    corrections,
    exports,
    google,
    mail_in,
    mcp_server,
    oauth,
    payments,
    statements,
    weekly,
    weekly_actions,
    weekly_reply,
    xlsx_sandbox,
)
from classeur.readers import pages as rpages

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Security Counterexamples
# ---------------------------------------------------------------------------

def test_xlsx_sandbox_blocks_quoted_sheet_smuggling_and_allows_xlfn():
    """Sheet names containing '"' cannot hide WEBSERVICE/DDE; _xlfn.XLOOKUP is permitted."""
    assert xlsx_sandbox._formula_problem("='A\"1'!A1+WEBSERVICE(A1)+'B\"2'!A1") is not None
    assert xlsx_sandbox._formula_problem("='A\"1'!A1+cmd|'/C calc'!A0+'B\"2'!A1") is not None
    assert xlsx_sandbox._formula_problem("=_xlfn.XLOOKUP(A1,B:B,C:C)") is None
    assert xlsx_sandbox._formula_problem("=_xlfn.WEBSERVICE(\"https://evil.test\")") is not None


def test_xlsx_sandbox_bounded_stream_caps_inflated_bytes():
    """_BoundedStream aborts reading once actual decompressed bytes exceed the budget."""
    budget = [10]
    stream = xlsx_sandbox._BoundedStream(io.BytesIO(b"x" * 25), budget)
    assert stream.read(6) == b"xxxxxx"
    with pytest.raises(ValueError, match="too large"):
        stream.read(10)


def test_exports_criterion_escapes_double_quotes():
    """Document text with '"&HYPERLINK(...)' cannot break out of Excel SUMIFS string literal."""
    payload = 'Total"&HYPERLINK("https://evil.com","click")&"'
    crit = exports._criterion(payload)
    assert '""&HYPERLINK(""https://evil.com"",""click"")&""' in crit


def test_runner_freezes_workbook_methods_before_user_script():
    """docker/xlsx-sandbox/runner.py saves unbound Workbook methods before exec(user_code)."""
    src = (ROOT / "docker/xlsx-sandbox/runner.py").read_text(encoding="utf-8")
    assert "orig_add_worksheet = xlsxwriter.Workbook.add_worksheet" in src
    assert "orig_add_format = xlsxwriter.Workbook.add_format" in src
    assert "orig_worksheets = xlsxwriter.Workbook.worksheets" in src
    assert "orig_close = xlsxwriter.Workbook.close" in src


def test_xlsx_sandbox_rejects_non_deflate_zip_and_pages_caps_snappy(tmp_path):
    """Non-STORED/DEFLATED zip methods (e.g. LZMA) are rejected; _unsnappy rejects huge varint claims."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_LZMA) as zf:
        zf.writestr("xl/workbook.xml", "<workbook/>")
    problems = xlsx_sandbox.validate_xlsx(buf.getvalue(), "https://example.test")
    assert any("compression" in p.lower() or "method" in p.lower() or "zip" in p.lower() for p in problems)

    # Snappy stream declaring 200 MB uncompressed size in varint (0x80 0x80 0x80 0x64)
    huge_varint = bytes([0x80, 0x80, 0x80, 0x64, 0x00])
    with pytest.raises(ValueError):
        rpages._unsnappy(huge_varint)

    # Pages reader rejects non-STORED/DEFLATED zip methods too
    lzma_pages = tmp_path / "bad.pages"
    with zipfile.ZipFile(lzma_pages, "w", compression=zipfile.ZIP_LZMA) as zf:
        zf.writestr("Index/Document.iwa", b"\x00\x00\x00\x00")
    with pytest.raises(ValueError, match="unsupported compression"):
        rpages.read_pages(lzma_pages)


def test_google_sign_up_forwards_may_link_and_owns_address_handles_missing_hd():
    """accounts.google_sign_up accepts and forwards may_link; google.owns_address tolerates missing hd."""
    sig = inspect.signature(accounts.google_sign_up)
    assert "may_link" in sig.parameters
    src = inspect.getsource(accounts.google_sign_up)
    assert "may_link=may_link" in src

    assert google.owns_address({"email": "user@corp.example"}) is False
    assert google.owns_address({"email": "user@corp.example", "hd": "corp.example"}) is True
    assert google.owns_address({"email": "user@gmail.com"}) is True


def test_billing_sub_status_rank_covers_all_statuses():
    """Every non-'none' Polar status has a rank, and terminal statuses outrank live statuses."""
    for status in billing.VALID_STATUSES - {"none"}:
        assert status in billing._SUB_STATUS_RANK
    max_live = max(billing._SUB_STATUS_RANK[s] for s in billing.LIVE_STATUSES)
    for terminal in ("canceled", "unpaid", "trial_ended", "incomplete_expired", "revoked"):
        assert billing._SUB_STATUS_RANK[terminal] > max_live


def test_oauth_blocks_nat64_ipv4_mapped_caps_table_and_intersects_scopes():
    """RFC 6052 NAT64 and non-global IPv4-mapped IPv6 are blocked; _counted stays <= 10,000; verify intersects scopes."""
    assert oauth._is_public_ip(ipaddress.ip_address("64:ff9b::127.0.0.1")) is False
    assert oauth._is_public_ip(ipaddress.ip_address("64:ff9b::169.254.169.254")) is False
    assert oauth._is_public_ip(ipaddress.ip_address("64:ff9b:1::10.0.0.1")) is False
    assert oauth._is_public_ip(ipaddress.ip_address("::ffff:127.0.0.1")) is False
    assert oauth._is_public_ip(ipaddress.ip_address("::ffff:10.0.0.1")) is False
    assert oauth._is_public_ip(ipaddress.ip_address("93.184.216.34")) is True

    # Table stays bounded at 10,000 even when all entries are fresh
    table = {f"198.51.100.{i // 256}:{i % 256}": oauth.collections.deque([1e18]) for i in range(10_005)}
    oauth._counted(table, "203.0.113.1", 60, 5)
    assert len(table) <= 10_000

    class FakeConn:
        def __init__(self, row):
            self._row = row

        def execute(self, sql, params=None):
            if "from oauth_tokens" in sql:
                return SimpleNamespace(fetchone=lambda: dict(self._row))
            return SimpleNamespace(fetchone=lambda: None)

    row = {
        "grant_id": 1, "user_id": 2, "team_id": 3, "client_name": "Test", "client_host": "test.example",
        "grant_scopes": ["read"], "token_scopes": ["read", "write"], "stale": False,
    }
    verified = oauth.verify(FakeConn(row), "tok")
    assert verified is not None and verified["scopes"] == ["read"]

    row_narrow = {**row, "grant_scopes": ["read", "write"], "token_scopes": ["read"]}
    verified_narrow = oauth.verify(FakeConn(row_narrow), "tok")
    assert verified_narrow is not None and verified_narrow["scopes"] == ["read"]


def test_mcp_server_checks_quota_before_embedding():
    """mcp_server checks Free-tier quota before burning an embedding call on search_passages."""
    assert callable(mcp_server._check_quota)
    assert "quota_checked" in inspect.signature(mcp_server._run).parameters
    src = inspect.getsource(mcp_server._call)
    assert src.index("_check_quota") < src.index("search.embed")


def test_weekly_reply_header_targets_checks_domain():
    """_header_targets rejects matching local-part on a foreign domain when expected_domain is known."""
    raw = b"From: u@example.com\r\nTo: 0123456789abcdef+w7@evil.example\r\n\r\nhi"
    msg = weekly_reply._parse_headers(raw)
    assert weekly_reply._header_targets(
        msg, "to", 7, "0123456789abcdef", "w", expected_domain="in.example.test"
    ) is False
    raw_ok = b"From: u@example.com\r\nTo: 0123456789abcdef+w7@in.example.test\r\n\r\nhi"
    msg_ok = weekly_reply._parse_headers(raw_ok)
    assert weekly_reply._header_targets(
        msg_ok, "to", 7, "0123456789abcdef", "w", expected_domain="in.example.test"
    ) is True


def test_weekly_actions_checks_used_at_before_unsubscribing():
    """perform() returns 'used' on a spent unsubscribe token without mutating email settings."""
    src = inspect.getsource(weekly_actions.perform)
    unsub_block = src[src.index('if do in ("unsubscribe", "unsubscribe_nudges"):'):]
    assert unsub_block.index('if row["used_at"] is not None:') < unsub_block.index("set_weekly_email")


def test_mail_in_refunds_exact_reservations_and_prunes_old_days():
    """_refund decrements exact per-envelope reservations and _key prunes stale UTC days."""
    h = mail_in.Handler(daily_max=5)
    old_day = date(2020, 1, 1)
    today = date(2026, 12, 6)
    h.counts[("a@in.test", old_day)] = 3
    h.counts[("a@in.test", today)] = 2
    env = SimpleNamespace(_reserved={("a@in.test", today): 2})
    h._refund(env)
    assert h.counts.get(("a@in.test", today), 0) == 0

    h._key("b@in.test")
    assert ("a@in.test", old_day) not in h.counts


def test_app_blocks_raw_html_fallback_and_passes_may_link():
    """app.py web() never serves .html/.htm files through FileResponse and passes may_link on Google sign-up."""
    src = (ROOT / "classeur/app.py").read_text(encoding="utf-8")
    assert 'suffix.lower() not in (".html", ".htm")' in src
    assert "may_link=google.owns_address(person)" in src


def test_schema_revokes_sleep_and_size_functions_and_fixes_overlapping_bank_lines():
    """schema.sql revokes sleep/size functions, keeps facts.stable_key alter, and scopes overlaps cross-document."""
    src = (ROOT / "classeur/schema.sql").read_text(encoding="utf-8")
    for fn in ("pg_sleep_for", "pg_sleep_until", "pg_database_size",
               "pg_total_relation_size", "pg_relation_size", "pg_table_size", "pg_indexes_size"):
        assert f"'{fn}'" in src
    assert "alter table facts   add column if not exists stable_key text;" in src
    assert "on a.team_id=b.team_id and a.document_id<>b.document_id and a.id<>b.id" in src


# ---------------------------------------------------------------------------
# Financial & Data Correctness Counterexamples
# ---------------------------------------------------------------------------

def test_quoted_amounts_4plus_digits_not_truncated():
    """4+ digit unformatted FX amounts extract full value in both payments.py and exports.py."""
    cases = [
        ("STRIPE 1250.00 USD", {(Decimal("1250.00"), "USD")}),
        ("OPENAI 10000.00 USD", {(Decimal("10000.00"), "USD")}),
        ("HOSTING 2450,99 EUR", {(Decimal("2450.99"), "EUR")}),
        ("POS 12345.67 GBP", {(Decimal("12345.67"), "GBP")}),
        ("WIRE 1,250.00 USD", {(Decimal("1250.00"), "USD")}),
    ]
    for label, expected in cases:
        assert payments.quoted_amounts(label) == expected
        assert exports._label_amounts(label) == expected


def test_net_used_preserves_negative_refund_sign_and_agrees_with_mismatch():
    """Negative invoice refund stays negative; signed net+tax==gross agrees with _amount_exceptions."""
    neg_refund = {"type": "invoice", "amount_net": None, "amount_tax": Decimal("-20.00"), "amount_gross": Decimal("-120.00")}
    val, basis = exports._net_used(neg_refund)
    assert val == Decimal("-100.00") and basis == "basis_calc"

    neg_tax = {"type": "invoice", "amount_net": Decimal("100.00"), "amount_tax": Decimal("-20.00"), "amount_gross": Decimal("80.00")}
    val2, basis2 = exports._net_used(neg_tax)
    assert val2 == Decimal("100.00") and basis2 == "basis_net"


def test_statements_year_0_safe_and_disambiguation_collision_free():
    """month_of('0000-01') returns None instead of ValueError; label suffixes stay case-insensitively unique."""
    assert statements.month_of("0000-01") is None
    assert statements.month_of("Jan 0000") is None
    assert statements.month_of("9999-12") == date(9999, 12, 1)

    grid = [
        ["Line", "Jan 2026", "Feb 2026", "Mar 2026"],
        ["Revenue", 10, 20, 30],
        ["Revenue (2)", 11, 21, 31],
        ["Revenue", 12, 22, 32],
        ["revenue", 13, 23, 33],
        ["Total", 46, 86, 126],
    ]
    st = statements._try_header(grid, 0, "P&L")
    assert st is not None
    folded = [line.label.casefold() for line in st.lines]
    assert len(folded) == len(set(folded))


def test_weekly_row_colspan_exact():
    """3-column row with trailing empty cell produces colspan='2' (1 + 2 == 3), not colspan='3'."""
    row_html = weekly._row([("A", ""), ("B", ""), ("", "")])
    assert 'colspan="2"' in row_html and 'colspan="3"' not in row_html


def test_corrections_money_decimal_and_cross_kind_selector():
    """money_decimal rejects numeric(14,2) rounding overflow; resolve_entity_selector falls back cross-kind by keys."""
    assert corrections.money_decimal(Decimal("999999999999.999")) is None
    assert corrections.money_decimal(1e26) is None
    assert corrections.money_decimal(Decimal("999999999999.99")) == Decimal("999999999999.99")

    selector = {"kind": "person", "is_me": False, "match_keys": ["vat:FR12345678901"], "names": []}
    rows = [
        {"id": 42, "kind": "company", "name": "Acme SAS", "is_me": False,
         "identifiers": {"vat": "FR12345678901"}, "aliases": [], "attributes": {}},
    ]
    found, err = corrections.resolve_entity_selector(None, selector, rows=rows)
    assert err is None and found is not None and found["id"] == 42


def test_charts_case_insensitive_validation_and_tiles_currency():
    """charts rejects case-insensitive duplicate y or x/y/series overlap, truncates wide names, drops non-money currency."""
    with pytest.raises(charts.ChartError):
        charts._validate_args({"kind": "bar", "title": "T", "query": "SELECT 1", "x": "month", "y": ["total", "TOTAL"]})
    with pytest.raises(charts.ChartError):
        charts._validate_args({"kind": "bar", "title": "T", "query": "SELECT 1", "x": "month", "y": ["MONTH"]})
    with pytest.raises(charts.ChartError):
        charts._validate_args({"kind": "bar", "title": "T", "query": "SELECT 1", "x": "month", "series": "MONTH"})

    # _build_tiles omits tile currency when unit != 'money'
    spec = {"kind": "tiles", "title": "KPIs", "unit": "count", "currency": "EUR", "subtitle": None, "decimals": None}
    desc = [SimpleNamespace(name="label", type_code=25), SimpleNamespace(name="value", type_code=23)]
    payload, _ = charts._build_tiles(spec, desc, [("Docs", 42)])
    assert payload["tiles"][0]["currency"] is None

    # _build_wide truncates long series names to MAX_LABEL_LEN
    long_col = "a" * 80
    spec_w = {
        "kind": "bar", "title": "Wide", "x": "m", "y": [long_col], "stacked": False,
        "unit": "count", "currency": None, "subtitle": None, "decimals": None,
    }
    desc_w = [SimpleNamespace(name="m", type_code=25), SimpleNamespace(name=long_col, type_code=23)]
    payload_w, _ = charts._build_wide(spec_w, desc_w, [("Jan", 10)])
    assert len(payload_w["series"][0]["name"]) <= charts.MAX_LABEL_LEN
