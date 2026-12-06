"""Factur-X / ZUGFeRD: the exact invoice data (CII XML) embedded in a PDF. Read it instead of guessing."""
from pathlib import Path

import defusedxml.ElementTree as SafeET  # refuses entity tricks in untrusted XML
from pypdf import PdfReader
from pypdf.errors import PyPdfError

_NAMES = {"factur-x.xml", "zugferd-invoice.xml", "xrechnung.xml"}
_NS = {
    "rsm": "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100",
    "ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100",
    "udt": "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100",
}
_ROOT = f"{{{_NS['rsm']}}}CrossIndustryInvoice"
_T = "rsm:SupplyChainTradeTransaction"
_S = f"{_T}/ram:ApplicableHeaderTradeSettlement"
_M = f"{_S}/ram:SpecifiedTradeSettlementHeaderMonetarySummation"


def einvoice_attachment(path: Path) -> tuple[str, bytes] | None:
    try:
        attachments = PdfReader(path).attachments
    except PyPdfError:
        return None  # unreadable or encrypted: the PDF reader decides what that means
    for name, contents in attachments.items():
        if name.lower() in _NAMES and contents:
            return name, contents[0]
    return None


def _text(root, path: str) -> str | None:
    el = root.find(path, _NS)
    return el.text.strip() if el is not None and el.text and el.text.strip() else None


def _date(root, path: str) -> str | None:
    value = _text(root, path)  # format 102 = YYYYMMDD
    return f"{value[:4]}-{value[4:6]}-{value[6:8]}" if value and len(value) == 8 and value.isdigit() else value


def _party(root, path: str) -> dict:
    return {
        "name": _text(root, f"{path}/ram:Name"),
        "vat": _text(root, f"{path}/ram:SpecifiedTaxRegistration/ram:ID[@schemeID='VA']"),
        "siren": _text(root, f"{path}/ram:SpecifiedLegalOrganization/ram:ID"),
    }


def parse_cii(xml: bytes) -> dict:
    root = SafeET.fromstring(xml)
    if root.tag != _ROOT:
        return {"format": root.tag}
    currency = _text(root, f"{_S}/ram:InvoiceCurrencyCode")
    taxes = root.findall(f"{_M}/ram:TaxTotalAmount", _NS)
    tax = next((t for t in taxes if t.get("currencyID") == currency), taxes[0] if taxes else None)
    agreement = f"{_T}/ram:ApplicableHeaderTradeAgreement"
    return {
        "number": _text(root, "rsm:ExchangedDocument/ram:ID"),
        "type_code": _text(root, "rsm:ExchangedDocument/ram:TypeCode"),
        "issue_date": _date(root, "rsm:ExchangedDocument/ram:IssueDateTime/udt:DateTimeString"),
        "due_date": _date(root, f"{_S}/ram:SpecifiedTradePaymentTerms/ram:DueDateDateTime/udt:DateTimeString"),
        "seller": _party(root, f"{agreement}/ram:SellerTradeParty"),
        "buyer": _party(root, f"{agreement}/ram:BuyerTradeParty"),
        "currency": currency,
        "net": _text(root, f"{_M}/ram:TaxBasisTotalAmount"),
        "tax": tax.text.strip() if tax is not None and tax.text else None,  # amounts stay exact strings
        "gross": _text(root, f"{_M}/ram:GrandTotalAmount"),
        "due_amount": _text(root, f"{_M}/ram:DuePayableAmount"),
    }


def _party_text(party: dict) -> str:
    ids = ", ".join(f"{label} {party[key]}" for key, label in (("vat", "VAT"), ("siren", "SIREN")) if party.get(key))
    return f"{party['name']} ({ids})" if ids else party["name"]


def einvoice_text(fields: dict) -> str:
    if "format" in fields:
        return f"E-invoice in an unsupported format ({fields['format']})"
    parts = [
        fields["number"] and f"Invoice {fields['number']}",
        fields["issue_date"] and f"issued {fields['issue_date']}",
        fields["due_date"] and f"due {fields['due_date']}",
        fields["seller"]["name"] and f"seller {_party_text(fields['seller'])}",
        fields["buyer"]["name"] and f"buyer {_party_text(fields['buyer'])}",
        fields["net"] and f"net {fields['net']}",
        fields["tax"] and f"tax {fields['tax']}",
        fields["gross"] and f"total {fields['gross']} {fields['currency'] or ''}".rstrip(),
    ]
    return " | ".join(p for p in parts if p)
