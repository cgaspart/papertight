import defusedxml
import pytest

from classeur.readers.einvoice import einvoice_text, parse_cii
from tests.helpers import CII_XML


def test_parse_cii():
    f = parse_cii(CII_XML)
    assert (f["number"], f["type_code"], f["issue_date"], f["due_date"]) == ("F-2026-0142", "380", "2026-10-03", "2026-11-02")
    assert f["seller"] == {"name": "ACME SAS", "vat": "FR12123456789", "siren": "123456789"}
    assert f["buyer"] == {"name": "Lumen Studio", "vat": None, "siren": None}
    assert (f["net"], f["tax"], f["gross"], f["due_amount"], f["currency"]) == ("250.00", "50.00", "300.00", "300.00", "EUR")


def test_einvoice_text():
    assert einvoice_text(parse_cii(CII_XML)) == (
        "Invoice F-2026-0142 | issued 2026-10-03 | due 2026-11-02"
        " | seller ACME SAS (VAT FR12123456789, SIREN 123456789) | buyer Lumen Studio"
        " | net 250.00 | tax 50.00 | total 300.00 EUR")


def test_non_cii_xml_is_marked_unknown():
    assert parse_cii(b"<Invoice xmlns='urn:oasis:names:specification:ubl:schema:xsd:Invoice-2'/>") == {
        "format": "{urn:oasis:names:specification:ubl:schema:xsd:Invoice-2}Invoice"}


def test_xml_entities_are_refused():
    with pytest.raises(defusedxml.EntitiesForbidden):
        parse_cii(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')
