from classeur.identity import load_me, match_keys, norm_name, normalize_identifiers, parse_identifiers, save_me


def test_siret_and_french_vat_give_the_siren():
    assert normalize_identifiers({"siret": "123 456 789 00012", "vat": "fr 12 123456789"}) == \
        {"siren": "123456789", "vat": "FR12123456789"}
    assert {"siren:123456789", "vat:FR12123456789"} <= match_keys({"vat": "FR12123456789"}, "company")


def test_bulgarian_vat_gives_the_eik():
    assert "eik:123456789" in match_keys(normalize_identifiers({"vat": "BG 123456789"}), "company")


def test_iban_email_phone_and_domain_are_normalized():
    ids = normalize_identifiers({"iban": "fr76 3000 6000 0112 3456 7890 189", "email": " Jason@Lumen-Studio.FR",
                                 "phones": ["+33 6 12 34 56 78"], "domain": "https://www.lumen-studio.fr/contact"})
    assert ids == {"iban": ["FR7630006000011234567890189"], "emails": ["jason@lumen-studio.fr"],
                   "phones": ["+33612345678"], "domains": ["lumen-studio.fr"]}
    assert "phone:612345678" in match_keys(normalize_identifiers({"phone": "06 12 34 56 78"}), "person")


def test_free_mail_domains_are_never_company_keys():  # Review Focus 2
    assert "domain:gmail.com" not in match_keys({"emails": ["a@gmail.com"]}, "company")
    assert "domain:lumen-studio.fr" in match_keys({"emails": ["jason@lumen-studio.fr"]}, "company")
    assert not any(k.startswith("domain:") for k in match_keys({"emails": ["jason@lumen-studio.fr"]}, "person"))


def test_names_compare_without_case_accents_or_legal_form():
    assert norm_name("LUMEN STUDIO S.A.S.") == norm_name("Lumen Studio SAS") == "lumen studio"
    assert norm_name("Écureuil & Fils SARL") == "ecureuil fils"
    assert norm_name("Акме ЕООД") == "акме"
    assert norm_name("NorthstarTech E00D") == norm_name("NorthstarTech EOOD") == "northstartech"  # a scan's zeros
    assert norm_name("Studio C0") == "studio c0"


def test_who_i_am_is_saved_normalized_and_replaced(conn):
    profile = [{"kind": "person", "name": "Camille Exemple", "aliases": ["C. Exemple"],
                "identifiers": {"emails": ["Camille@Exemple.fr"]}},
               {"kind": "company", "name": "Atelier Exemple SARL", "aliases": [],
                "identifiers": {"siret": "98765432100015"}}]
    save_me(conn, profile)
    save_me(conn, profile)  # saving again replaces, never adds
    me = load_me(conn)
    assert [(e["kind"], e["name"]) for e in me] == [("person", "Camille Exemple"), ("company", "Atelier Exemple SARL")]
    assert me[0]["identifiers"] == {"emails": ["camille@exemple.fr"]} and me[1]["identifiers"] == {"siren": "987654321"}


def test_parse_identifiers_accepts_flexible_keys_separators_and_bare_values():
    parsed, errors = parse_identifiers("\n".join([
        "emails: Camille@Exemple.fr, billing@exemple.fr",
        "tva = FR45 987 654 321",
        "uic 205123456",
        "- siret: 987 654 321 00015",
        "FR76 3000 6000 0112 3456 7890 189",
        "BG72PRCB92301455037801",
        "other@exemple.fr",
        "+33 6 12 34 56 78",
        "https://www.exemple.fr/about",
        "atelier.fr",
    ]))
    assert errors == []
    assert parsed == {
        "siren": "987654321",
        "eik": "205123456",
        "vat": "FR45987654321",
        "iban": ["BG72PRCB92301455037801", "FR7630006000011234567890189"],
        "emails": ["billing@exemple.fr", "camille@exemple.fr", "other@exemple.fr"],
        "phones": ["+33612345678"],
        "domains": ["atelier.fr", "exemple.fr"],
    }


def test_parse_identifiers_infers_bare_vat_and_reports_unrecognized_or_invalid_lines():
    parsed, errors = parse_identifiers("BG205123456")
    assert errors == [] and parsed == {"vat": "BG205123456"}

    parsed, errors = parse_identifiers("\n".join([
        "123456789",          # ambiguous bare 9 digits (SIREN vs EIK)
        "siren: 12345",       # wrong length
        "eik: 1234",          # wrong length
        "foo: bar",           # unknown key
        "email:",             # missing value
        "domain: localhost",  # no dot
    ]))
    assert parsed == {}
    assert len(errors) == 6
    assert "prefix" in errors[0]
    assert "9 digits" in errors[1]
    assert "9 or 13" in errors[2]
    assert 'unknown key "foo"' in errors[3]
    assert "missing value" in errors[4]
    assert "dot" in errors[5]


def test_normalize_identifiers_drops_scrambled_or_garbage_values():
    ids = normalize_identifiers({
        "siren": ["12 Rue Exemple 75001 Paris", "BG205123456", "201999999X", "??"],
        "eik": ["+49 30 5550100", "Germany", "K0000000001", "??"],
        "vat": ["+49 30 5550101", "0033612345678", "Example Corp", "??"],
        "iban": ["info@exemple.fr", "www.exemple.fr", "FR0000000000000000000000000", "??"],
        "emails": ["www.exemple.fr", "Example Corp", "??"],
        "phones": ["10 Example Quay Dublin 1 D01 X999", "info@exemple.fr", "123", "??"],
        "domains": ["Example Corp", "1.000000", "??"],
    })
    assert ids == {}


def test_normalize_identifiers_accepts_non_eu_tax_ids_and_skips_masked_email_keys():
    assert normalize_identifiers({"vat": ["201999999X"]}) == {"vat": "201999999X"}
    assert normalize_identifiers({"vat": ["0109999999999"]}) == {"vat": "0109999999999"}
    assert normalize_identifiers({"emails": ["cam***@gmail.com"]}) == {"emails": ["cam***@gmail.com"]}
    assert not any(k.startswith("email:") for k in match_keys({"emails": ["cam***@gmail.com"]}, "person"))
