"""Weekly email replies: +w tag parsing, DKIM verification, mail-in filing, and no-extraction flag."""
import asyncio
import base64
from datetime import UTC, date, datetime
import smtplib
import socket
import subprocess
from types import SimpleNamespace

import dkim
import pytest
from psycopg.types.json import Jsonb

from classeur import emails, mail_out
from classeur.extraction import needs_extraction
from classeur.identity import save_me
from classeur.mail_in import serve
from classeur.readers.mail import read_eml_bytes
from classeur.resolve import resolve_all
from classeur.store import add_file, get_document
from tests.helpers import ME, extracted, invoice_answer, make_eml, make_pdf, process_all
from tests.test_agent import StubLLM, reply as llm_reply


@pytest.fixture(scope="module")
def rsa_keypair():
    priv = subprocess.run(["openssl", "genrsa", "-traditional", "1024"], check=True, capture_output=True).stdout
    pub_der = subprocess.run(
        ["openssl", "rsa", "-pubout", "-outform", "DER"], input=priv, check=True, capture_output=True,
    ).stdout
    txt = f"v=DKIM1; k=rsa; p={base64.b64encode(pub_der).decode()}".encode()
    return priv, txt


@pytest.fixture
def post(conn, conn2, admin, data_dir, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    who = {}
    for name, team in (("camille", 1), ("sam", 2)):
        row = admin.execute(
            "insert into users (team_id, name, email) values (%s, %s, %s) returning id, mail_in",
            [team, name, f"{name}@example.com"],
        ).fetchone()
        who[name] = row["mail_in"] + "@in.example.test"
        who[f"{name}_id"] = row["id"]
        who[f"{name}_local"] = row["mail_in"]
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = serve(port, host="127.0.0.1", daily_max=2, max_bytes=200_000, check_seconds=5)

    def send(to, raw=None):
        with smtplib.SMTP("127.0.0.1", port) as client:
            return client.sendmail("camille@example.com", to, raw or make_eml())
    try:
        yield SimpleNamespace(send=send, port=port, **who)
    finally:
        server.stop()


def _signed_eml(priv: bytes, domain: bytes, from_addr: str, body: str = "We lost Hosting Co.") -> bytes:
    raw = (
        f"From: {from_addr}\r\n"
        f"To: 3f9c0a1b2c3d4e5f+w1@in.example.test\r\n"
        f"Subject: Re: Your week\r\n"
        f"Message-ID: <reply-1@example.com>\r\n"
        f"\r\n"
        f"{body}\r\n"
    ).encode()
    sig = dkim.sign(raw, b"s1", domain, priv, include_headers=[b"from", b"to", b"subject", b"message-id"])
    return sig + raw


def test_parse_local():
    from classeur.weekly_reply import parse_local
    assert parse_local("3f9c0a1b2c3d4e5f+w812") == ("3f9c0a1b2c3d4e5f", "w", 812)
    assert parse_local("3F9C0A1B2C3D4E5F+W42") == ("3f9c0a1b2c3d4e5f", "w", 42)
    assert parse_local("3f9c0a1b2c3d4e5f") == ("3f9c0a1b2c3d4e5f", None, None)
    assert parse_local("3f9c0a1b2c3d4e5f+x1") is None
    assert parse_local("3f9c0a1b2c3d4e5f+w0") is None
    assert parse_local("not-a-hex-address") is None


def test_a_signed_reply_from_the_person_is_verified(rsa_keypair):
    from classeur.weekly_reply import verify
    priv, txt = rsa_keypair
    msg = _signed_eml(priv, b"example.com", "Camille <camille@example.com>")
    assert verify(msg, "camille@example.com", dnsfunc=lambda name, **k: txt if name == b"s1._domainkey.example.com." else None) == (True, True)
    # Parent signing domain is also aligned (From user@sub.example.com signed by d=example.com).
    sub_msg = _signed_eml(priv, b"example.com", "camille@sub.example.com")
    assert verify(sub_msg, "camille@sub.example.com", dnsfunc=lambda name, **k: txt if name == b"s1._domainkey.example.com." else None) == (True, True)


def test_a_forged_from_is_not_verified(rsa_keypair):
    from classeur.weekly_reply import verify
    priv, txt = rsa_keypair
    msg = _signed_eml(priv, b"evil.example", "camille@example.com")
    assert verify(msg, "camille@example.com", dnsfunc=lambda name, **k: txt if name == b"s1._domainkey.evil.example." else None) == (False, True)


def test_someone_else_is_neither(rsa_keypair):
    from classeur.weekly_reply import verify
    priv, txt = rsa_keypair
    msg = _signed_eml(priv, b"example.com", "other@example.com")
    assert verify(msg, "camille@example.com", dnsfunc=lambda name, **k: txt if name == b"s1._domainkey.example.com." else None) == (False, False)


def _insert_weekly(admin, user_id: int) -> int:
    return admin.execute(
        """insert into weekly_emails (team_id, user_id, week, status, sent_at, subject, content)
           values (1, %s, %s, 'sent', now(), 'Your week', '{}') returning id""",
        [user_id, date(2026, 11, 30)],
    ).fetchone()["id"]


def test_auto_replies_are_ignored(post, admin, conn, monkeypatch):
    from classeur import weekly_reply
    monkeypatch.setattr(weekly_reply, "verify", lambda raw, email, **kw: (True, True))
    wid = _insert_weekly(admin, post.camille_id)
    tagged = f"{post.camille_local}+w{wid}@in.example.test"
    raw = make_eml(
        subject="Automatic reply: Your week",
        body="Out of office until Monday.",
        attachments=(),
        to=tagged,
        headers={"Auto-Submitted": "auto-replied", "Message-ID": "<ooo-1@example.com>"},
    )
    post.send(tagged, raw)
    row = conn.execute("select status from weekly_replies where weekly_email_id = %s", [wid]).fetchone()
    assert row is not None and row["status"] == "ignored"


def test_the_same_reply_twice_is_recorded_once(post, admin, conn, monkeypatch):
    from classeur import weekly_reply
    monkeypatch.setattr(weekly_reply, "verify", lambda raw, email, **kw: (True, True))
    wid = _insert_weekly(admin, post.camille_id)
    tagged = f"{post.camille_local}+w{wid}@in.example.test"
    raw = make_eml(
        subject="Re: Your week",
        body="We lost Hosting Co.",
        attachments=(),
        to=tagged,
        headers={"Message-ID": "<dup-1@example.com>"},
    )
    post.send(tagged, raw)
    post.send(tagged, raw)
    rows = conn.execute("select id, status from weekly_replies where weekly_email_id = %s", [wid]).fetchall()
    assert len(rows) == 1 and rows[0]["status"] == "waiting"


def test_tagged_mail_is_accepted_and_counted_on_the_base_address(post, admin, conn, monkeypatch):
    from classeur import weekly_reply
    monkeypatch.setattr(weekly_reply, "verify", lambda raw, email, **kw: (False, True))
    wid = _insert_weekly(admin, post.camille_id)
    tagged = f"{post.camille_local}+w{wid}@in.example.test"
    # daily_max is 2: one plain message + one tagged message fills the base address's cap.
    post.send(post.camille, make_eml(subject="one", attachments=(), headers={"Message-ID": "<m1@example.com>"}))
    post.send(tagged, make_eml(subject="two", attachments=(), to=tagged, headers={"Message-ID": "<m2@example.com>"}))
    with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
        post.send(tagged, make_eml(subject="three", attachments=(), to=tagged, headers={"Message-ID": "<m3@example.com>"}))
    assert refused.value.recipients[tagged][0] == 452


def test_a_reply_gets_no_email_record_but_its_attachment_is_read(conn, data_dir, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    tagged = "3f9c0a1b2c3d4e5f+w812@in.example.test"
    pdf = make_pdf(["Invoice #42 from Hosting Co"])
    raw = make_eml(
        subject="Re: Your week",
        body="Here is June's invoice.",
        to=tagged,
        attachments=(("june.pdf", pdf, "application/pdf"),),
    )
    parsed = read_eml_bytes(raw)
    assert parsed.parsed.get("weekly_reply") == 812

    doc_id, _ = add_file(conn, raw, "Re Your week.eml")
    process_all(conn)

    eml_doc = get_document(conn, doc_id)
    child = conn.execute("select * from documents where parent_id = %s and filename = 'june.pdf'", [doc_id]).fetchone()
    assert eml_doc["parsed"].get("weekly_reply") == 812
    assert needs_extraction(eml_doc, 2) is False
    assert eml_doc["status"] == "done"
    assert child is not None
    child_elems = conn.execute("select count(*) as n from elements where document_id = %s", [child["id"]]).fetchone()["n"]
    assert needs_extraction(child, child_elems) is True
    assert child["status"] == "extracting"


def test_free_teams_still_get_550_on_a_tag(post, conn, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    tagged = f"{post.camille_local}+w1@in.example.test"
    with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
        post.send(tagged)
    assert refused.value.recipients[tagged][0] == 550


def _seed_team_with_hosting(admin, conn):
    save_me(conn, ME)
    us = {"name": "Atelier Exemple SARL"}
    hosting = {"name": "Hosting Co GmbH", "identifiers": {"vat": ["DE123456789"]}}
    for m in (2, 3, 4, 5, 8, 9, 10):
        inv = invoice_answer(hosting, us, gross=61.92, number=f"H-{m}", when=f"2026-{m:02d}-02")
        inv["facts"] = []
        extracted(conn, inv, filename=f"h{m}.pdf")
    resolve_all(conn)
    hosting_id = conn.execute("select id from entities where name = 'Hosting Co GmbH'").fetchone()["id"]
    user = admin.execute("select id, email from users where team_id = 1 limit 1").fetchone()
    if user is None:
        user = admin.execute(
            "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x') returning id, email"
        ).fetchone()
    from classeur import weekly
    content = weekly.content_for(conn, user["id"], date(2026, 11, 30), "en")
    wid = admin.execute(
        """insert into weekly_emails (team_id, user_id, week, status, sent_at, message_id, subject, content)
           values (1, %s, %s, 'sent', now(), '<weekly-1@example.test>', 'Your week: 2 missing invoices', %s)
           returning id""",
        [user["id"], date(2026, 11, 30), Jsonb(content)],
    ).fetchone()["id"]
    return user, wid, hosting_id


def _queue_reply(conn, wid: int, raw: bytes, *, verified: bool, from_matches: bool, message_id: str = "<r1@example.com>") -> int:
    doc_id, _ = add_file(conn, raw, "Re Your week.eml")
    return conn.execute(
        """insert into weekly_replies (weekly_email_id, document_id, message_id, verified, from_matches, status)
           values (%s, %s, %s, %s, %s, 'waiting') returning id""",
        [wid, doc_id, message_id, verified, from_matches],
    ).fetchone()["id"]


def _reply_eml(from_addr: str, *, subject: str, body: str, message_id: str, attachments=()) -> bytes:
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = "3f9c0a1b2c3d4e5f+w1@in.example.test"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg.set_content(body)
    for name, data, mime in attachments:
        mt, st = mime.split("/")
        msg.add_attachment(data, maintype=mt, subtype=st, filename=name)
    return msg.as_bytes()


def test_a_verified_reply_applies_at_once(admin, conn, data_dir, monkeypatch):
    from classeur import weekly_reply
    user, wid, hosting_id = _seed_team_with_hosting(admin, conn)
    raw = _reply_eml(
        "camille@example.com",
        subject="Re: Your week: 2 missing invoices",
        body="We lost Hosting Co as a supplier.\n\nOn Mon, 30 Nov 2026, papertight wrote:\n> MISSING\n> Hosting Co",
        message_id="<r-verified@example.com>",
    )
    rid = _queue_reply(conn, wid, raw, verified=True, from_matches=True, message_id="<r-verified@example.com>")

    llm = StubLLM([
        llm_reply(calls=[("state_fact", {
            "subject_id": hosting_id, "predicate": "relationship_ended",
            "value": "No longer a supplier", "happens_at": "2026-11-30",
        })]),
        llm_reply("Updated."),
    ])
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda to, subject, text, html=None, **kw: sent.append((to, subject, text, html, kw)) or "re_ans")

    handled = asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 0, tzinfo=UTC), llm=llm))
    assert handled == 1

    row = conn.execute("select status, result from weekly_replies where id = %s", [rid]).fetchone()
    assert row["status"] == "done" and len(row["result"]["applied"]) == 1 and row["result"]["waiting"] == []
    fact = conn.execute("select predicate from current_facts where subject = %s and predicate = 'relationship_ended'", [hosting_id]).fetchone()
    assert fact is not None

    assert len(sent) == 1
    to, subject, text, html, kw = sent[0]
    assert to == user["email"]
    assert subject == "Re: Your week: 2 missing invoices"
    assert kw["headers"]["In-Reply-To"] == "<r-verified@example.com>"
    assert "/w/" in html and "Undo" in text and "\u2014" not in text + html


def test_an_unverified_reply_from_the_person_waits(admin, conn, client, data_dir, monkeypatch):
    from classeur import weekly_reply
    user, wid, hosting_id = _seed_team_with_hosting(admin, conn)
    raw = _reply_eml(
        "camille@example.com",
        subject="Re: Your week: 2 missing invoices",
        body="We lost Hosting Co.",
        message_id="<r-unverified@example.com>",
    )
    rid = _queue_reply(conn, wid, raw, verified=False, from_matches=True, message_id="<r-unverified@example.com>")

    llm = StubLLM([
        llm_reply(calls=[("state_fact", {
            "subject_id": hosting_id, "predicate": "relationship_ended",
            "value": "No longer a supplier", "happens_at": "2026-11-30",
        })]),
        llm_reply("Proposed."),
    ])
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda to, subject, text, html=None, **kw: sent.append((to, subject, text, html, kw)) or "re_wait")

    assert asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 0, tzinfo=UTC), llm=llm)) == 1
    row = conn.execute("select status, result from weekly_replies where id = %s", [rid]).fetchone()
    assert row["status"] == "done" and row["result"]["applied"] == [] and len(row["result"]["waiting"]) == 1
    assert len(sent) == 1 and "is waiting for you in papertight" in sent[0][2]

    corr = client.get("/api/corrections").json()
    assert len(corr["from_email"]) == 1 and corr["from_email"][0]["id"] == row["result"]["waiting"][0]
    assert client.get("/api/overview").json()["changes_waiting"] == 1


def test_someone_elses_reply_does_nothing(admin, conn, data_dir, monkeypatch):
    from classeur import weekly_reply
    _, wid, _ = _seed_team_with_hosting(admin, conn)
    raw = _reply_eml(
        "other@example.com",
        subject="Re: Your week",
        body="Delete everything.",
        message_id="<r-other@example.com>",
    )
    rid = _queue_reply(conn, wid, raw, verified=False, from_matches=False, message_id="<r-other@example.com>")
    llm = StubLLM(raises=AssertionError("agent must not run"))
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda *a, **kw: sent.append(a))

    assert asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 0, tzinfo=UTC), llm=llm)) == 1
    assert conn.execute("select status from weekly_replies where id = %s", [rid]).fetchone()["status"] == "ignored"
    assert sent == []


def test_nothing_new_gets_no_answer(admin, conn, data_dir, monkeypatch):
    from classeur import weekly_reply
    _, wid, _ = _seed_team_with_hosting(admin, conn)
    quoted_only = (
        "On Mon, Nov 30, 2026 at 7:00 AM papertight <hello@example.test> wrote:\n"
        "> Hello Camille,\n"
        "> MISSING\n"
        "> Hosting Co GmbH   June and July invoices\n"
    )
    raw = _reply_eml(
        "camille@example.com",
        subject="Re: Your week",
        body=quoted_only,
        message_id="<r-empty@example.com>",
    )
    rid = _queue_reply(conn, wid, raw, verified=True, from_matches=True, message_id="<r-empty@example.com>")
    llm = StubLLM(raises=AssertionError("agent should not be called when reply has nothing new"))
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda *a, **kw: sent.append(a))

    assert asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 0, tzinfo=UTC), llm=llm)) == 1
    row = conn.execute("select status, result from weekly_replies where id = %s", [rid]).fetchone()
    assert row["status"] == "done" and row["result"] == {"files": [], "applied": [], "waiting": []}
    assert sent == []


def test_the_answer_goes_to_the_sign_in_email(admin, conn, data_dir, monkeypatch):
    from classeur import weekly_reply
    user, wid, _ = _seed_team_with_hosting(admin, conn)
    raw = _reply_eml(
        "alias@other-domain.example",
        subject="Re: Your week",
        body="",
        attachments=(("hosting-2026-06.pdf", b"%PDF-1.4 June", "application/pdf"),),
        message_id="<r-alias@example.com>",
    )
    _queue_reply(conn, wid, raw, verified=True, from_matches=True, message_id="<r-alias@example.com>")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda to, subject, text, html=None, **kw: sent.append((to, text)) or "re_alias")

    assert asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 0, tzinfo=UTC))) == 1
    assert len(sent) == 1 and sent[0][0] == user["email"] and "hosting-2026-06.pdf" in sent[0][1]


def test_a_reply_is_not_a_chat_question(admin, conn, data_dir, monkeypatch):
    from classeur import weekly_reply
    _, wid, hosting_id = _seed_team_with_hosting(admin, conn)
    raw = _reply_eml(
        "camille@example.com",
        subject="Re: Your week",
        body="No invoice in June.",
        message_id="<r-noq@example.com>",
    )
    _queue_reply(conn, wid, raw, verified=True, from_matches=True, message_id="<r-noq@example.com>")
    llm = StubLLM([
        llm_reply(calls=[("dismiss_missing", {"line": 1, "months": ["2026-06"]})]),
        llm_reply("Dismissed June."),
    ])
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setattr(mail_out, "send", lambda *a, **kw: "re_q")

    assert asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 0, tzinfo=UTC), llm=llm)) == 1
    assert conn.execute("select count(*) as n from questions").fetchone()["n"] == 0
    # Verify June was actually dismissed by the extra tool!
    from classeur.missing import find_missing
    [gap] = find_missing(conn, date(2026, 11, 30))
    assert gap["months"] == ["2026-07"]


def test_dismiss_missing_rejects_unlisted_months(admin, conn, data_dir, monkeypatch):
    from classeur import weekly_reply
    _, wid, _ = _seed_team_with_hosting(admin, conn)
    raw = _reply_eml(
        "camille@example.com",
        subject="Re: Your week",
        body="Ignore May.",
        message_id="<r-badmonth@example.com>",
    )
    _queue_reply(conn, wid, raw, verified=True, from_matches=True, message_id="<r-badmonth@example.com>")
    llm = StubLLM([
        llm_reply(calls=[("dismiss_missing", {"line": 1, "months": ["2026-05"]})]),
        llm_reply("Cannot dismiss unlisted month."),
    ])
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda *a, **kw: sent.append(a) or "re_bad")

    assert asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 0, tzinfo=UTC), llm=llm)) == 1
    assert conn.execute("select count(*) as n from dismissals").fetchone()["n"] == 0
    assert sent == []


def test_dkim_replay_wrong_target_and_body_length_tag_are_not_verified(rsa_keypair):
    from classeur.weekly_reply import verify
    priv, txt = rsa_keypair
    dns = lambda name, **k: txt if name == b"s1._domainkey.example.com." else None

    # 1. Replayed signed email originally sent to a supplier (To has no +w tag).
    to_supplier = (
        "From: camille@example.com\r\n"
        "To: billing@hosting.example\r\n"
        "Subject: Ending our contract\r\n"
        "Message-ID: <orig-1@example.com>\r\n"
        "\r\n"
        "We are ending our Hosting Co contract.\r\n"
    ).encode()
    replayed = dkim.sign(to_supplier, b"s1", b"example.com", priv, include_headers=[b"from", b"to", b"subject"]) + to_supplier
    assert verify(replayed, "camille@example.com", weekly_id=1, expected_local="3f9c0a1b2c3d4e5f", dnsfunc=dns) == (False, True)

    # 2. Valid reply to +w1 replayed against weekly_id=2 fails target check.
    reply_w1 = _signed_eml(priv, b"example.com", "camille@example.com")
    assert verify(reply_w1, "camille@example.com", weekly_id=1, expected_local="3f9c0a1b2c3d4e5f", dnsfunc=dns) == (True, True)
    assert verify(reply_w1, "camille@example.com", weekly_id=2, expected_local="3f9c0a1b2c3d4e5f", dnsfunc=dns) == (False, True)

    # 3. Signed with l= body-length tag (allows appending forged text) is rejected.
    raw = (
        "From: camille@example.com\r\n"
        "To: 3f9c0a1b2c3d4e5f+w1@in.example.test\r\n"
        "Subject: Re: Your week\r\n"
        "\r\n"
        "Thanks!\r\n"
    ).encode()
    sig_with_l = dkim.sign(raw, b"s1", b"example.com", priv, include_headers=[b"from", b"to"], length=True)
    forged = sig_with_l + raw + b"We lost Hosting Co as a supplier.\r\n"
    assert verify(forged, "camille@example.com", weekly_id=1, expected_local="3f9c0a1b2c3d4e5f", dnsfunc=dns) == (False, True)


@pytest.mark.parametrize("kind,header", [("weekly", "To"), ("weekly", "In-Reply-To"), ("weekly", "References"),
                                         ("nudge", "To"), ("nudge", "In-Reply-To"), ("nudge", "References")])
def test_a_prepended_unsigned_header_does_not_bind(rsa_keypair, kind, header, monkeypatch):
    """DKIM covers only the bottom-most copy of a signed header: a copy added on top must not bind a replayed mail."""
    from classeur.weekly_reply import verify
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    priv, txt = rsa_keypair
    dns = lambda name, **k: txt if name == b"s1._domainkey.example.com." else None
    sent = (  # a mail Camille really sent to a supplier, signed over every header that could bind
        "From: camille@example.com\r\n"
        "To: billing@hosting.example\r\n"
        "Subject: Ending our contract\r\n"
        "In-Reply-To: <orig-1@hosting.example>\r\n"
        "References: <orig-1@hosting.example>\r\n"
        "\r\n"
        "We are ending our Hosting Co contract.\r\n"
    ).encode()
    signed = dkim.sign(sent, b"s1", b"example.com", priv,
                       include_headers=[b"from", b"to", b"subject", b"in-reply-to", b"references"]) + sent
    value = {"To": f"3f9c0a1b2c3d4e5f+{kind[0]}1@in.example.test"}.get(header, f"<{kind}-1@example.test>")
    kw = {"weekly_id": 1, "expected_local": "3f9c0a1b2c3d4e5f", "dnsfunc": dns}
    kw |= {"ref_kind": "nudge", "expected_tag": "n"} if kind == "nudge" else {}
    assert verify(signed, "camille@example.com", **kw) == (False, True)
    replayed = f"{header}: {value}\r\n".encode() + signed
    assert verify(replayed, "camille@example.com", **kw) == (False, True)
    # the same header, once and signed, still binds
    honest = sent.replace(b"billing@hosting.example" if header == "To" else b"<orig-1@hosting.example>", value.encode())
    honest = dkim.sign(honest, b"s1", b"example.com", priv,
                       include_headers=[b"from", b"to", b"subject", b"in-reply-to", b"references"]) + honest
    assert verify(honest, "camille@example.com", **kw) == (True, True)


@pytest.mark.parametrize("kind", ["nudge", "weekly"])
def test_a_header_hidden_behind_a_bare_cr_does_not_bind(rsa_keypair, kind, monkeypatch):
    """Python's parser ends a header line at a bare CR, dkimpy does not: headers hidden that way are read by one only."""
    from classeur.weekly_reply import from_matches, verify
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    priv, txt = rsa_keypair
    dns = lambda name, **k: txt if name == b"s1._domainkey.example.com." else None
    sent = (  # a mail Camille really sent to a supplier
        "From: camille@example.com\r\n"
        "To: billing@hosting.example\r\n"
        "Subject: Ending our contract\r\n"
        "\r\n"
        "We are ending our Hosting Co contract.\r\n"
    ).encode()
    signed = dkim.sign(sent, b"s1", b"example.com", priv,
                       include_headers=[b"from", b"to", b"subject", b"in-reply-to", b"references"]) + sent
    hidden = b"In-Reply-To: <nudge-1@example.test>" if kind == "nudge" else b"To: 3f9c0a1b2c3d4e5f+w1@in.example.test"
    probe = b"X-A: a\rFrom: camille@example.com\r" + hidden + b"\r\nX-Pad: x\r\r\n" + signed
    assert dkim.verify(probe, dnsfunc=dns)                   # dkimpy sees X-A and X-Pad only: the signature holds
    kw = {"weekly_id": 1, "expected_local": "3f9c0a1b2c3d4e5f", "dnsfunc": dns}
    kw |= {"ref_kind": "nudge", "expected_tag": "n"} if kind == "nudge" else {}
    assert verify(probe, "camille@example.com", **kw) == (False, False)
    assert not from_matches(probe, "camille@example.com")
    mixed = signed.replace(b"\r\nSubject:", b"\nSubject:", 1)  # a bare LF among CRLF lines: refused too
    assert verify(mixed, "camille@example.com", **kw) == (False, False)


def test_reply_failure_marks_failed_and_never_retries(admin, conn, data_dir, monkeypatch):
    from classeur import weekly_reply
    _, wid, _ = _seed_team_with_hosting(admin, conn)
    raw = _reply_eml(
        "camille@example.com",
        subject="Re: Your week",
        body="We lost Hosting Co.",
        message_id="<r-crash@example.com>",
    )
    rid = _queue_reply(conn, wid, raw, verified=True, from_matches=True, message_id="<r-crash@example.com>")

    calls = 0

    class _Completions:
        async def create(self, *a, **kw):
            nonlocal calls
            calls += 1
            raise RuntimeError("boom with Hosting Co secret")

    boom_llm = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))

    assert asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 0, tzinfo=UTC), llm=boom_llm)) == 1
    assert conn.execute("select status from weekly_replies where id = %s", [rid]).fetchone()["status"] == "failed"
    # Second run must NOT pick it up again.
    assert asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 1, tzinfo=UTC), llm=boom_llm)) == 0
    assert calls == 1
    from classeur import telemetry_store
    reply_errs = [e for e in telemetry_store.export_rows({}, limit=100) if e.get("event") == "weekly.reply_error"]
    assert len(reply_errs) == 1 and "Hosting Co secret" not in str(reply_errs)


def test_unverified_dismiss_sends_confirm_link_and_does_not_act_until_clicked(anon, admin, conn, data_dir, monkeypatch):
    from classeur import weekly_reply
    import re
    user, wid, _ = _seed_team_with_hosting(admin, conn)
    raw = _reply_eml(
        "camille@example.com",
        subject="Re: Your week",
        body="No invoice in June.",
        message_id="<r-unver-dismiss@example.com>",
    )
    _queue_reply(conn, wid, raw, verified=False, from_matches=True, message_id="<r-unver-dismiss@example.com>")
    llm = StubLLM([
        llm_reply(calls=[("dismiss_missing", {"line": 1, "months": ["2026-06"]})]),
        llm_reply("Queued confirmation link."),
    ])
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda to, subject, text, html=None, **kw: sent.append((to, text, kw)) or "re_unv")

    assert asyncio.run(weekly_reply.process_waiting(datetime(2026, 11, 30, 9, 0, tzinfo=UTC), llm=llm)) == 1
    # Not dismissed yet!
    from classeur.missing import find_missing
    assert find_missing(conn, date(2026, 11, 30))[0]["months"] == ["2026-06", "2026-07"]
    assert len(sent) == 1 and sent[0][0] == user["email"]
    # References header includes both weekly Message-ID and reply Message-ID.
    refs = sent[0][2]["headers"]["References"]
    assert "<weekly-1@example.test>" in refs and "<r-unver-dismiss@example.com>" in refs
    # Extract confirm token from answer and POST it.
    match = re.search(r"/w/([A-Za-z0-9_-]+)", sent[0][1])
    assert match is not None
    assert anon.post(f"/api/w/{match.group(1)}").json() == {"status": "done"}
    assert find_missing(conn, date(2026, 11, 30))[0]["months"] == ["2026-07"]


def test_reply_text_strips_html_outlook_digest_and_wrapped_french_gmail():
    from email.message import EmailMessage
    from classeur.weekly_reply import reply_text

    # HTML-only Outlook reply with no '>' markers and quoted weekly buttons.
    outlook = EmailMessage()
    outlook["From"] = "camille@example.com"
    outlook["To"] = "3f9c0a1b2c3d4e5f+w1@in.example.test"
    outlook["Subject"] = "Re: Your week: 2 missing invoices"
    outlook.set_content(
        "<html><body><p>Sending June tomorrow.</p>"
        "<p>De\u00a0: papertight &lt;hello@example.test&gt;<br>"
        "Envoyé\u00a0: lundi 30 novembre 2026 07:05<br>Objet\u00a0: Your week: 2 missing invoices</p>"
        "<p>MISSING</p><p>Hosting Co GmbH</p><p>No longer a supplier</p></body></html>",
        subtype="html",
    )
    cleaned = reply_text(outlook.as_bytes(), weekly_subject="Your week: 2 missing invoices")
    assert cleaned == "Sending June tomorrow."
    assert "No longer a supplier" not in cleaned

    # French Gmail reply whose attribution wraps across 3 lines.
    fr_gmail = _reply_eml(
        "camille@example.com",
        subject="Re: Votre semaine",
        body=(
            "Pas de facture en juin.\n\n"
            "Le lun. 30 nov. 2026 à 07:05,\n"
            "papertight <hello@example.test>\n"
            "a écrit\u00a0:\n"
            "MANQUANTS\nHosting Co GmbH\nN’est plus fournisseur"
        ),
        message_id="<r-fr-wrap@example.com>",
    )
    assert reply_text(fr_gmail, weekly_subject="Votre semaine") == "Pas de facture en juin."


def test_record_ignores_non_sent_weekly_email(admin, conn, data_dir):
    from classeur import weekly_reply
    user_id = admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x') returning id"
    ).fetchone()["id"]
    wid = admin.execute(
        "insert into weekly_emails (team_id, user_id, week, status) values (1, %s, '2026-11-30', 'failed') returning id",
        [user_id],
    ).fetchone()["id"]
    raw = _reply_eml("camille@example.com", subject="Re: Your week", body="Hi", message_id="<r-failed@example.com>")
    doc_id, _ = add_file(conn, raw, "r.eml")
    assert weekly_reply.record(conn, {"id": user_id, "email": "camille@example.com"}, wid, doc_id, raw, verified=True, from_matches_flag=True) is None
