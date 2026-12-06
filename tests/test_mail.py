import base64
import mailbox
from email import message_from_bytes, policy
from email.message import EmailMessage

import pytest

from classeur.readers.mail import html_to_text, read_eml, read_mbox
from tests.helpers import make_eml, write


def test_eml_headers_body_and_attachments(tmp_path):
    r = read_eml(write(tmp_path, "m.eml", make_eml()))
    assert r.elements[0].kind == "email_header" and r.elements[0].locator == {"part": "headers"}
    assert r.elements[0].text == ("From: Jason Martin <jason@lumen-studio.fr> | To: me@example.com"
                                  " | Date: Fri, 20 Nov 2026 09:14:00 +0100 | Subject: Devis refonte")
    assert [e.text for e in r.elements[1:]] == ["Bonjour,", "On peut faire jeudi ?", "Jason"]
    assert r.elements[2].locator == {"part": "body", "paragraph": 2}
    assert [c.filename for c in r.children] == ["devis.pdf"]          # the 100-byte inline logo is skipped
    assert r.parsed["date"] == "2026-11-20T09:14:00+01:00" and r.parsed["bulk"] is False
    assert r.parsed["headers"]["subject"] == "Devis refonte"


def test_newsletter_is_flagged_bulk(tmp_path):
    r = read_eml(write(tmp_path, "n.eml", make_eml(headers={"List-Unsubscribe": "<mailto:stop@news.example>"})))
    assert r.parsed["bulk"] is True


def test_html_to_text():
    assert html_to_text("<p>Bonjour&nbsp;Jason</p><style>p{}</style><div>Ligne 2<br>Ligne 3</div>") == \
        "Bonjour Jason\n\nLigne 2\nLigne 3"


def test_html_only_body(tmp_path):
    r = read_eml(write(tmp_path, "h.eml", make_eml(html="<p>Bonjour&nbsp;Jason</p><div>Ligne 2<br>Ligne 3</div>")))
    assert [e.text for e in r.elements if e.kind == "email_body"] == ["Bonjour Jason", "Ligne 2\nLigne 3"]


def test_forwarded_email_becomes_child(tmp_path):
    outer = EmailMessage()
    outer["Subject"] = "Fwd"
    outer.set_content("voir ci-dessous")
    outer.add_attachment(message_from_bytes(make_eml(), policy=policy.default))   # message/rfc822
    r = read_eml(write(tmp_path, "f.eml", outer.as_bytes()))
    children = list(r.children)
    assert [c.filename for c in children] == ["forwarded.eml"] and b"Devis refonte" in children[0].data


def test_mbox_messages_become_children(tmp_path):
    box = mailbox.mbox(tmp_path / "all.mbox")
    box.add(make_eml())
    box.add(make_eml(subject="Autre"))
    box.flush()
    r = read_mbox(tmp_path / "all.mbox")
    assert [c.filename for c in r.children] == ["00001.eml", "00002.eml"]
    assert (r.elements, r.parsed) == ([], {"messages": 2})


def test_html_table_cells_stay_apart():
    assert html_to_text("<table><tr><td>Total HT</td><td>250,00 €</td></tr></table>") == "Total HT | 250,00 €"


PDF_B64 = base64.b64encode(b"%PDF-1.4 facture").decode()

# Apple Mail, rich text: the attachment sits inside multipart/alternative > multipart/mixed.
APPLE_RICH = f"""From: Jason Martin <jason@lumen-studio.fr>
To: me@example.com
Subject: Facture
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="ALT"

--ALT
Content-Type: text/plain; charset=utf-8

Bonjour, voici la facture.

Cordialement
--ALT
Content-Type: multipart/mixed; boundary="MIX"

--MIX
Content-Type: text/html; charset=utf-8

<p>Bonjour, voici la facture.</p>
--MIX
Content-Type: application/pdf; name="facture.pdf"
Content-Disposition: inline; filename="facture.pdf"
Content-Transfer-Encoding: base64

{PDF_B64}
--MIX
Content-Type: text/html; charset=utf-8

<p>Cordialement</p>
--MIX--
--ALT--
""".encode()

# Apple Mail, plain text: text after the attachment is a second text/plain part.
APPLE_PLAIN = f"""From: Jason Martin <jason@lumen-studio.fr>
Subject: Facture
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="MIX"

--MIX
Content-Type: text/plain; charset=utf-8

Bonjour, ci-joint la facture.
--MIX
Content-Type: application/pdf; name="facture.pdf"
Content-Disposition: inline; filename="facture.pdf"
Content-Transfer-Encoding: base64

{PDF_B64}
--MIX
Content-Type: text/plain; charset=utf-8

Merci de régler avant vendredi.
--MIX--
""".encode()


def test_apple_mail_rich_text_attachment_is_found(tmp_path):
    r = read_eml(write(tmp_path, "a.eml", APPLE_RICH))
    assert [(c.filename, c.data) for c in r.children] == [("facture.pdf", b"%PDF-1.4 facture")]
    assert [e.text for e in r.elements if e.kind == "email_body"] == ["Bonjour, voici la facture.", "Cordialement"]


def test_text_after_an_attachment_stays_in_the_body(tmp_path):
    r = read_eml(write(tmp_path, "p.eml", APPLE_PLAIN))
    assert [c.filename for c in r.children] == ["facture.pdf"]
    assert [e.text for e in r.elements if e.kind == "email_body"] == [
        "Bonjour, ci-joint la facture.", "Merci de régler avant vendredi."]


ADDR = "3f9c2e17b4d5a60c@in.example.test"
PLAIN = ("From: Jason Martin <jason@lumen-studio.fr> | To: me@example.com"
         " | Date: Fri, 20 Nov 2026 09:14:00 +0100 | Subject: Devis refonte")


def header(r):
    return [e.text for e in r.elements if e.kind == "email_header"]


def test_header_is_as_today_when_mail_in_is_off(tmp_path):
    r = read_eml(write(tmp_path, "m.eml", make_eml(subject="Fwd: Devis", to=ADDR)))
    assert header(r) == [PLAIN.replace("me@example.com", ADDR).replace("Devis refonte", "Fwd: Devis")]


def test_header_without_a_mail_in_address_is_as_today(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    assert header(read_eml(write(tmp_path, "m.eml", make_eml()))) == [PLAIN]


def test_mail_in_address_is_left_out_of_to_and_cc(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    r = read_eml(write(tmp_path, "m.eml", make_eml(to=f"Me <me@example.com>, {ADDR}", cc=ADDR.upper())))
    assert header(r) == [PLAIN.replace("To: me@example.com", "To: Me <me@example.com>")]
    assert ADDR in r.parsed["headers"]["to"]


def test_non_ascii_display_name_is_kept_readable(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    r = read_eml(write(tmp_path, "m.eml", make_eml(to=f"Comptoir Électrique <a@b.fr>, {ADDR}")))
    assert "To: Comptoir Électrique <a@b.fr> |" in header(r)[0]


@pytest.mark.parametrize("subject", ["Fwd: Devis", "FW: Devis", "Fw:Devis", "TR : Devis", "WG: Devis", "RV: Devis",
                                     "ENC: Devis", "I: Devis", "Doorst: Devis"])
def test_hand_forward_has_no_header_line(tmp_path, monkeypatch, subject):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    r = read_eml(write(tmp_path, "m.eml", make_eml(subject=subject, to=ADDR)))
    assert header(r) == []
    assert [e.text for e in r.elements] == ["Bonjour,", "On peut faire jeudi ?", "Jason"]
    assert [c.filename for c in r.children] == ["devis.pdf"] and r.parsed["headers"]["subject"] == subject


@pytest.mark.parametrize("subject", ["Devis refonte", "Info: Devis", "Transfert: Devis", "Re: Fwd: Devis"])
def test_mail_sent_straight_to_the_address_keeps_its_header_without_to(tmp_path, monkeypatch, subject):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    r = read_eml(write(tmp_path, "m.eml", make_eml(subject=subject, to=ADDR)))
    assert header(r) == [PLAIN.replace("To: me@example.com | ", "").replace("Devis refonte", subject)]


def test_forward_that_copies_a_colleague_keeps_its_header(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    r = read_eml(write(tmp_path, "m.eml", make_eml(subject="Fwd: Devis", to=ADDR, cc="Sam <sam@example.com>")))
    assert header(r) == ["From: Jason Martin <jason@lumen-studio.fr> | Cc: Sam <sam@example.com>"
                         " | Date: Fri, 20 Nov 2026 09:14:00 +0100 | Subject: Fwd: Devis"]


def test_forward_with_no_to_at_all_keeps_its_header(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    r = read_eml(write(tmp_path, "m.eml", make_eml(subject="Fwd: Devis", to=None)))
    assert header(r) == ["From: Jason Martin <jason@lumen-studio.fr>"
                         " | Date: Fri, 20 Nov 2026 09:14:00 +0100 | Subject: Fwd: Devis"]


def test_an_attached_email_with_a_huge_subject_is_read_quickly(tmp_path):
    import time
    inner = b"Subject: " + b"a " * 1_000_000 + b"\r\nFrom: a@b.example\r\n\r\nhello\r\n"
    outer = (b"From: x@y.example\r\nSubject: Fwd\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"
             b"--B\r\nContent-Type: text/plain\r\n\r\nsee attached\r\n--B\r\nContent-Type: message/rfc822\r\n"
             b"Content-Disposition: attachment; filename=inner.eml\r\n\r\n" + inner + b"--B--\r\n")
    started = time.monotonic()
    result = read_eml(write(tmp_path, "outer.eml", outer))
    assert time.monotonic() - started < 5 and [c.filename for c in result.children] == ["inner.eml"]
