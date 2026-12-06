import hashlib
import urllib.error

import pytest

from classeur import emails, mail_out


def test_every_kind_renders_in_both_languages():
    values = {"access": {"link": "https://x/invite/t", "name": "Camille"}, "reset": {"link": "https://x/invite/t"},
              "deleted": {"scope": "team"}, "signup_alert": {"email": "a@b.c", "people": 3, "admin_url": "https://x/admin"}}
    for kind in emails.KINDS:
        for lang in ("en", "fr"):
            subject, text, html = emails.render(kind, lang, **values[kind])
            assert subject and text and html.startswith("<") and f'<html lang="{lang if kind != "signup_alert" else "en"}">' in html
            assert "\u2014" not in subject + text + html  # no em dash


def test_access_puts_the_link_in_text_and_button(monkeypatch):
    monkeypatch.delenv("APP_URL", raising=False)
    monkeypatch.setenv("PUBLIC_HOSTS", "docs.example.test")
    subject, text, html = emails.render("access", "fr", link="https://x/invite/abc", name="")
    assert subject == "Votre lien d’accès à papertight"
    assert text.startswith("Bonjour,\n") and "https://x/invite/abc" in text
    assert 'href="https://x/invite/abc"' in html and "Choisir un mot de passe</a>" in html
    assert 'src="https://docs.example.test/email-logo.png"' in html  # the folded p; a lime "p" square if images are off


def test_the_logo_the_emails_point_at_is_served():
    from pathlib import Path
    assert (Path(__file__).parent.parent / "web/public" / emails._logo().rsplit("/", 1)[1]).is_file()


def test_html_escapes_values():
    _, text, html = emails.render("access", "en", link="https://x/invite/t", name="<b>Sam</b>")
    assert "Hello <b>Sam</b>," in text and "&lt;b&gt;Sam&lt;/b&gt;" in html and "<b>Sam</b>" not in html


def test_deleted_says_what_went():
    assert "within about a week" in emails.render("deleted", "en", scope="team")[1]
    assert "other members" in emails.render("deleted", "en", scope="user")[1]


def test_html_carries_every_paragraph_of_the_text():
    from html import escape
    for kind, lang, values in (("reset", "fr", {"link": "https://x/invite/t"}), ("deleted", "fr", {"scope": "user"}),
                               ("signup_alert", "en", {"email": "a@b.c", "people": 3, "admin_url": "https://x/a"})):
        _, text, html = emails.render(kind, lang, **values)
        assert all(escape(p) in html for p in text.split("\n\n"))


def test_alert_is_english_and_unknown_language_falls_back():
    assert emails.render("signup_alert", "fr", email="a@b.c", people=2, admin_url="u")[0] == "New sign-up: a@b.c"
    assert emails.render("reset", "de", link="l")[0] == "Choose a new papertight password"


def test_text_layout():
    text = emails.render("access", "en", link="https://x/invite/t")[1]
    assert text == ("Hello,\n\nYour papertight space is ready.\n\nOpen this link to choose a password:\n\n"
                    "https://x/invite/t\n\nThe link works once, for 14 days.\n\n"
                    "If you did not ask for this, ignore this email. Without a password nobody can use the account.\n\n"
                    "Questions? Reply to this email, a person reads it.\n\npapertight")


@pytest.fixture
def sent(admin, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    calls = []
    monkeypatch.setattr(mail_out, "send", lambda to, subject, text, html=None: calls.append((to, subject)) or "id-1")
    return calls


def test_deliver_sends_and_logs_only_a_hash(admin, sent):
    assert emails.deliver("reset", " Camille@Example.com ", "en", link="l") == "sent"
    assert sent == [("camille@example.com", "Choose a new papertight password")]
    row = admin.execute("select * from mail_log").fetchone()
    assert row["to_hash"] == hashlib.sha256(b"camille@example.com").hexdigest() and row["resend_id"] == "id-1"
    assert "example.com" not in str(row)


def test_deliver_is_off_without_a_key(admin, sent, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    assert emails.deliver("reset", "a@b.c", link="l") == "off" and sent == []
    assert admin.execute("select count(*) as n from mail_log").fetchone()["n"] == 0


def test_other_kinds_do_not_use_up_an_addresss_caps(admin, sent):
    h = emails.address_hash("owner@example.com")
    for _ in range(5):
        admin.execute("insert into mail_log (kind, to_hash) values ('signup_alert', %s)", (h,))
    assert emails.deliver("reset", "owner@example.com", link="l") == "sent"


def test_fourth_mail_to_one_address_in_an_hour_is_limited(admin, sent):
    for to in ("a@b.c", "A@B.C", " a@b.c"):
        assert emails.deliver("reset", to, link="l") == "sent"
    assert emails.deliver("reset", "a@b.c", link="l") == "limited" and len(sent) == 3


def test_sixth_mail_to_one_address_in_a_day_is_limited(admin, sent):
    admin.execute("""insert into mail_log (kind, to_hash, sent_at)
                     select 'reset', %s, now() - make_interval(hours => h) from unnest(array[2, 6, 10, 15, 20]) h""",
                  [emails.address_hash("a@b.c")])
    assert emails.deliver("reset", "a@b.c", link="l") == "limited"
    assert emails.deliver("reset", "other@b.c", link="l") == "sent" and len(sent) == 1


def test_no_cap_on_everyone_together(admin, sent):
    admin.execute("insert into mail_log (kind, to_hash) select 'reset', md5(g::text) from generate_series(1, 500) g")
    assert emails.deliver("reset", "new@b.c", link="l") == "sent"


def test_transport_errors_become_failed(admin, sent, monkeypatch):
    for exc in (urllib.error.HTTPError("u", 403, "no", {}, None), urllib.error.URLError("down"), TimeoutError()):
        def boom(*a, exc=exc, **k):
            raise exc
        monkeypatch.setattr(mail_out, "send", boom)
        assert emails.deliver("reset", f"{type(exc).__name__}@b.c", link="l") == "failed"
    assert admin.execute("select count(*) as n from mail_log where error is not null").fetchone()["n"] == 3


def test_old_rows_are_swept(admin, sent):
    admin.execute("insert into mail_log (kind, to_hash, sent_at) values ('reset', 'x', now() - interval '31 days')")
    emails.deliver("reset", "a@b.c", link="l")
    assert admin.execute("select count(*) as n from mail_log where to_hash = 'x'").fetchone()["n"] == 0


def test_odd_failures_are_failed_and_count_toward_the_cap(admin, sent, monkeypatch):
    for exc in (ConnectionResetError(), KeyError("id"), ValueError("bad json")):
        def boom(*a, exc=exc, **k):
            raise exc
        monkeypatch.setattr(mail_out, "send", boom)
        assert emails.deliver("reset", "a@b.c", link="l") == "failed"
    assert emails.deliver("reset", "a@b.c", link="l") == "limited"


def test_send_logged_counts_and_logs(admin, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    seen = []

    def fake_send(to, subject, text, html=None, **extra):
        seen.append((to, subject, extra))
        return "w-1"

    monkeypatch.setattr(mail_out, "send", fake_send)
    status = emails.send_logged(
        "weekly", "Camille@Example.com", "Your week", "Plain",
        emails.shell("en", "Your week", "Pre", "<p>Hi</p>", []),
        reply_to="abcd1234abcd1234+w1@in.example",
    )
    assert status == "sent"
    assert seen == [("camille@example.com", "Your week", {"reply_to": "abcd1234abcd1234+w1@in.example"})]
    row = admin.execute("select kind, resend_id from mail_log").fetchone()
    assert row == {"kind": "weekly", "resend_id": "w-1"}
