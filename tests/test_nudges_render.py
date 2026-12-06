"""Nudge emails: every template, EN and FR, from fixed copy and stored data."""
from datetime import UTC, date, datetime
from urllib.parse import parse_qs, urlparse

import pytest

from classeur import nudges, weekly

USER = {"id": 1, "team_id": 1, "email": "a@example.com", "lang": "en", "name": "Camille Dupont",
        "created_at": datetime(2026, 11, 20, tzinfo=UTC)}
LINKS = {"upload": "https://x.test/home", "document": "https://x.test/documents/7", "unsubscribe": "https://x.test/u/abc",
         "signed_up": "2026-11-20"}
FACT = {"id": 3, "predicate": "notice_deadline", "title": "Lease notice", "value": "Notice by registered letter",
        "translations": {"fr": {"title": "Préavis du bail", "description": "Préavis par lettre recommandée"}},
        "happens_at": datetime(2027, 3, 31, tzinfo=UTC), "stable_key": "k", "document_id": 7, "filename": "lease.pdf",
        "page": 4}


def due(email, **kw):
    base = dict(email=email, dedupe_key=email, fact=None, document=None, remind_on=None)
    if email in ("2a", "4a", "2b"):
        base["fact"] = FACT
    if email == "filed":
        base["document"] = {"id": 7, "filename": "lease.pdf"}
    return nudges.Due(**{**base, **kw})


ALL = ["1a", "1b", "1c", "2a", "4a", "2b", "filed"]


def render(email, lang="en", **kw):
    return nudges.render(due(email, **kw), {**USER, "lang": lang}, LINKS, today=date(2027, 3, 1))


@pytest.mark.parametrize("lang", ["en", "fr"])
@pytest.mark.parametrize("email", ALL)
def test_every_email_has_the_privacy_footer_in_both_languages(email, lang):
    from html import escape

    from classeur import emails
    _, text, html = render(email, lang)
    line = emails.PRIVACY[lang]
    assert line in text and "- papertight" in text
    assert escape(line) in html and "- papertight" in html
    if email == "filed":
        assert "Unsubscribe" not in text and "Se désabonner" not in text
    else:
        assert LINKS["unsubscribe"] in text and LINKS["unsubscribe"] in html


@pytest.mark.parametrize("lang", ["en", "fr"])
@pytest.mark.parametrize("email", ALL)
def test_no_email_names_a_person(email, lang):
    subject, text, html = render(email, lang)
    assert "Alex" not in text + html and "Camille" not in subject + text + html


def test_2a_shows_title_value_page_and_reminder():
    subject, text, html = render("2a", remind_on=date(2027, 3, 1))
    assert subject == "Lease notice: 31 March 2027"
    for s in ("lease.pdf", "Notice by registered letter", "(page 4)", "papertight will remind you on 1 March 2027."):
        assert s in text
    assert "<strong" in html and "Open the document" in html


def test_2a_without_reminder_promises_nothing():
    _, text, html = render("2a")
    assert "remind" not in (text + html).lower()


def test_1c_shows_signup_date():
    assert "20 November 2026" in render("1c")[1]
    assert "20 novembre 2026" in render("1c", "fr")[1]


def test_ask_link_carries_question_and_filename():
    _, text, _ = render("2a")
    url = next(w for w in text.split() if "/chat?q=" in w)
    assert parse_qs(urlparse(url).query)["q"] == ["What happens if I miss the notice deadline? (lease.pdf)"]
    assert nudges.ask_link("Q?", "a b.pdf").endswith("/chat?q=Q%3F%20%28a%20b.pdf%29")


def test_html_escapes_filename():
    _, _, html = render("filed", document={"id": 7, "filename": "<b>.pdf"})
    assert "&lt;b&gt;.pdf" in html and "<b>.pdf" not in html


def test_french_is_localized_and_typographic():
    subject, text, _ = render("2a", "fr")
    assert subject == "Préavis du bail\u00a0: 31 mars 2027"
    assert "Préavis par lettre recommandée" in text
    assert render("1a", "fr")[0].startswith("Envoyez")


@pytest.mark.parametrize("email", ALL)
def test_french_uses_non_breaking_spaces(email):
    _, text, html = render(email, "fr")
    for out in (text, html):
        assert " :" not in out and " ?" not in out and " !" not in out and "« " not in out
    assert "\u00a0:" in text  # label lines and unsubscribe


def test_french_question_has_nbsp_before_question_mark():
    _, text, html = render("2a", "fr")
    assert "\u00a0?" in text and "\u00a0?" in html


def test_french_action_lines_have_nbsp_before_colon():
    assert "Envoyer un document\u00a0: http" in render("1a", "fr")[1]
    assert "Ouvrir le document\u00a0: http" in render("2a", "fr")[1]
    assert "L'ouvrir\u00a0: http" in render("filed", "fr")[1]
    assert "Se désabonner\u00a0: http" in render("1a", "fr")[1]
    assert "Upload a document: http" in render("1a")[1] and "Unsubscribe: http" in render("1a")[1]


def test_1b_labels_the_examples_once():
    _, text, html = render("1b")
    assert text.count("Examples:") == 1 and html.count("Examples:") == 1
    assert "- A lease renews for 3 years" in text and "Example:" not in text.replace("Examples:", "")
    assert text.count("Exemples") == 0 and render("1b", "fr")[1].count("Exemples\u00a0:") == 1


def test_2a_without_a_page_prints_none():
    _, text, html = render("2a", fact={**FACT, "page": None})
    assert "(page" not in text + html


def test_fact_without_translations_falls_back_in_french():
    subject, text, _ = render("2a", "fr", fact={**FACT, "translations": None})
    assert subject.startswith("Lease notice") and "Notice by registered letter" in text


def test_4a_has_its_title_and_reminder_only_when_set():
    subject, text, _ = render("4a", remind_on=date(2027, 3, 1))
    assert text.startswith("One more date worth knowing") and subject == "Lease notice: 31 March 2027"
    assert "remind you on 1 March 2027" in text
    assert "remind" not in render("4a")[1]


def test_1c_in_french():
    subject, text, _ = render("1c", "fr")
    assert subject == "Dernier message de papertight" and "20 novembre 2026" in text
    assert "Se désabonner" in text


def test_2b_title_counts_days():
    assert "In 30 days: Lease notice" in render("2b")[1]


def test_format_long_date():
    assert weekly.format_long_date("2027-03-31", "en") == "31 March 2027"
    assert weekly.format_long_date("2027-03-31", "fr") == "31 mars 2027"
    assert weekly.format_long_date("2027-03-01", "fr") == "1er mars 2027"


def test_filed_lists_several_documents_in_one_email():
    several = {"id": 7, "filename": "bail.pdf", "filenames": ["bail.pdf", "<avenant>.pdf", "état.pdf"]}
    subject, text, html = render("filed", document=several)
    assert subject == "papertight filed 3 documents"
    assert "- bail.pdf\n- <avenant>.pdf\n- état.pdf" in text and "&lt;avenant&gt;.pdf" in html
    assert "Open them: https://x.test/documents/7" in text and "What's in it?" not in text
    subject, text, html = render("filed", "fr", document=several)
    assert subject == "papertight a classé 3 documents" and "- état.pdf" in text and "Les ouvrir : http" in text


def test_filed_for_one_document_is_unchanged():
    subject, text, _ = render("filed")
    assert subject == "papertight filed lease.pdf"
    assert text.startswith("Got it\n\npapertight filed lease.pdf. It's being read now.\n\nOpen it: https://x.test/documents/7")
    assert "What's in it?: " in text


def test_2b_on_the_day_and_the_day_before():
    def heading(lang, today):
        return nudges.render(due("2b"), {**USER, "lang": lang}, LINKS, today=today)[1].split("\n", 1)[0]
    assert heading("en", date(2027, 3, 31)) == "Today: Lease notice"
    assert heading("en", date(2027, 3, 30)) == "Tomorrow: Lease notice"
    assert heading("en", date(2027, 3, 29)) == "In 2 days: Lease notice"
    assert heading("fr", date(2027, 3, 31)) == "Aujourd'hui : Préavis du bail"
    assert heading("fr", date(2027, 3, 30)) == "Demain : Préavis du bail"
