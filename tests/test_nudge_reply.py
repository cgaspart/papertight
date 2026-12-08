"""A reply to a nudge email files its attachments, on any plan. Every other mail-in rule stays as it was."""
import smtplib
import socket
from datetime import UTC, datetime
from email import message_from_bytes, policy
from types import SimpleNamespace

import dkim
import pytest

from classeur import telemetry_store, weekly_reply
from classeur.mail_in import serve
from tests.helpers import make_eml
from tests.test_weekly_reply import rsa_keypair  # noqa: F401  the DKIM key the weekly reply tests sign with

DOMAIN = "in.example.test"
PDF = b"%PDF-1.4 lease 2026"
LEASE = (("Lease_2026.pdf", PDF, "application/pdf"),)
SIGNED = (b"from", b"to", b"subject", b"in-reply-to")
CHECK_FAILED = "This reply could not be checked. Upload the file on papertight instead."


@pytest.fixture
def post(conn, conn2, admin, data_dir, monkeypatch, rsa_keypair):
    """Camille and Dana in team 1, Sam in team 2, every team on Free. Mail signed by example.com's key checks out."""
    monkeypatch.setenv("MAIL_IN_DOMAIN", DOMAIN)
    monkeypatch.setenv("BILLING_ENABLED", "on")
    priv, txt = rsa_keypair
    real = weekly_reply.verify
    monkeypatch.setattr(weekly_reply, "verify", lambda *a, **kw: real(
        *a, **kw, dnsfunc=lambda name, **k: txt if name == b"s1._domainkey.example.com." else None))
    who = {}
    for name, team in (("camille", 1), ("dana", 1), ("sam", 2)):
        row = admin.execute("insert into users (team_id, name, email) values (%s, %s, %s) returning id, mail_in",
                            [team, name, f"{name}@example.com"]).fetchone()
        who[name], who[f"{name}_id"] = row["mail_in"], row["id"]
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = serve(port, host="127.0.0.1", daily_max=2, max_bytes=200_000, check_seconds=5)

    def send(to, raw):
        with smtplib.SMTP("127.0.0.1", port) as client:
            return client.sendmail("camille@example.com", to, raw)

    def rcpt(to) -> int:
        with smtplib.SMTP("127.0.0.1", port) as client:
            client.ehlo()
            client.mail("camille@example.com")
            return client.rcpt(to)[0]
    try:
        yield SimpleNamespace(send=send, rcpt=rcpt, port=port, priv=priv, **who)
    finally:
        server.stop()


def nudge(admin, user_id: int, team: int = 1, *, email="1a", status="sent", days=1) -> int:
    return admin.execute(
        """insert into nudge_emails (team_id, user_id, email, dedupe_key, status, sent_at)
           values (%s, %s, %s, %s, %s, now() - make_interval(days => %s)) returning id""",
        [team, user_id, email, f"{email}:{status}:{days}", status, days]).fetchone()["id"]


def eml(to, nid, *, attachments=LEASE, headers=None, inline=(), sender="camille@example.com") -> bytes:
    """Camille's reply, as her mail app would send it: the small signature logo inline, In-Reply-To the nudge
    (none when nid is None: a fresh mail)."""
    thread = {"In-Reply-To": f"<nudge-{nid}@example.test>"} if nid is not None else {}
    msg = message_from_bytes(make_eml(subject="Re: Your papertight is empty", body="Here it is.", attachments=attachments,
                                      to=to, headers={**thread, **(headers or {})}), policy=policy.default)
    msg.replace_header("From", sender)
    for name, data in inline:
        msg.add_attachment(data, maintype="image", subtype="png", filename=name, disposition="inline")
    return msg.as_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def signed(priv, raw: bytes, headers=SIGNED, domain=b"example.com") -> bytes:
    return dkim.sign(raw, b"s1", domain, priv, include_headers=list(headers)) + raw


def tagged(local, nid) -> str:
    return f"{local}+n{nid}@{DOMAIN}"


def names(c):
    return [d["filename"] for d in c.execute("select filename from documents where parent_id is null order by id")]


def filed(admin):
    return admin.execute("""select user_id, team_id, document_id, reply_to_id, status, dedupe_key from nudge_emails
                            where email = 'filed' order by id""").fetchall()


def test_free_team_untagged_mail_still_refused(post, admin, conn):
    nudge(admin, post.camille_id)  # a sent nudge opens its own tagged address, never the plain one
    to = f"{post.camille}@{DOMAIN}"
    with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
        post.send(to, make_eml())
    assert refused.value.recipients[to][0] == 550 and names(conn) == []


def test_free_team_plus_w_still_refused(post, admin, conn):
    wid = admin.execute("""insert into weekly_emails (team_id, user_id, week, status, sent_at, subject, content)
                           values (1, %s, '2026-11-30', 'sent', now(), 'Your week', '{}') returning id""",
                        [post.camille_id]).fetchone()["id"]
    to = f"{post.camille}+w{wid}@{DOMAIN}"
    with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
        post.send(to, make_eml(to=to))
    assert refused.value.recipients[to][0] == 550 and names(conn) == []


def test_free_team_nudge_reply_files_attachments_only(post, admin, conn, conn2, capfd):
    nid = nudge(admin, post.camille_id)
    to = tagged(post.camille, nid)
    post.send(to.upper(), signed(post.priv, eml(to, nid)))  # addresses are not case-sensitive
    assert names(conn) == ["Lease_2026.pdf"] and names(conn2) == []  # no .eml of the reply, no signature logo
    doc = conn.execute("select id from documents").fetchone()["id"]
    assert [dict(r) for r in filed(admin)] == [{"user_id": post.camille_id, "team_id": 1, "document_id": doc,
                                                "reply_to_id": nid, "status": "queued", "dedupe_key": f"filed:{doc}"}]
    events = [e for e in telemetry_store.export_rows({}, limit=100) if e["event"] == "nudge.reply"]
    assert [(e["files"], e["team_id"], e["user_id"]) for e in events] == [(1, 1, post.camille_id)]
    out = capfd.readouterr().out
    assert f"user {post.camille_id}" in out and "Lease" not in out and "empty" not in out and post.camille not in out


def test_the_same_reply_twice_files_and_confirms_once(post, admin, conn):
    nid = nudge(admin, post.camille_id)
    raw = signed(post.priv, eml(tagged(post.camille, nid), nid))
    post.send(tagged(post.camille, nid), raw)
    post.send(tagged(post.camille, nid), raw)  # a retry by the sending server
    assert names(conn) == ["Lease_2026.pdf"] and len(filed(admin)) == 1


def test_mixed_envelope_files_only_the_nudge_reply(post, admin, conn):
    nid = nudge(admin, post.camille_id)
    plain = f"{post.camille}@{DOMAIN}"
    refused = post.send([plain, tagged(post.camille, nid)], signed(post.priv, eml(tagged(post.camille, nid), nid)))
    assert refused[plain][0] == 550                          # the plain address keeps its own rule, even beside a tag
    assert names(conn) == ["Lease_2026.pdf"]                 # so the email itself is never filed


@pytest.mark.parametrize("case", ["unsigned", "another domain's key", "someone else", "bound to another nudge",
                                  "bound to a weekly email", "a replayed mail with In-Reply-To prepended",
                                  "a replayed mail with To prepended"])
def test_nudge_reply_unverified_gets_554(post, admin, conn, case):
    nid = nudge(admin, post.camille_id)
    other = nudge(admin, post.camille_id, email="1b")
    to = tagged(post.camille, nid)
    raw = {
        "unsigned": lambda: eml(to, nid),
        "another domain's key": lambda: signed(post.priv, eml(to, nid), domain=b"evil.example"),
        "someone else": lambda: signed(post.priv, eml(to, nid, sender="mallory@example.com")),
        # neither To nor Cc signed: only In-Reply-To can bind, and it points elsewhere
        "bound to another nudge": lambda: signed(post.priv, eml(to, other), headers=(b"from", b"subject", b"in-reply-to")),
        "bound to a weekly email": lambda: signed(post.priv, eml(to, nid, headers={"References": f"<weekly-{nid}@example.test>"})
                                                  .replace(f"<nudge-{nid}@".encode(), b"<other@"),
                                                  headers=(b"from", b"subject", b"in-reply-to", b"references")),
        # a signed mail Camille sent elsewhere, with an unsigned copy of a binding header added on top
        "a replayed mail with In-Reply-To prepended": lambda: f"In-Reply-To: <nudge-{nid}@example.test>\r\n".encode()
        + signed(post.priv, eml("billing@hosting.example", None, headers={"In-Reply-To": "<orig@example.com>"})),
        "a replayed mail with To prepended": lambda: f"To: {to}\r\n".encode()
        + signed(post.priv, eml("billing@hosting.example", None, headers={"In-Reply-To": "<orig@example.com>"})),
    }[case]()
    with pytest.raises(smtplib.SMTPDataError) as err:
        post.send(to, raw)
    assert err.value.smtp_code == 554 and err.value.smtp_error.decode() == CHECK_FAILED
    assert names(conn) == [] and filed(admin) == []


def test_a_replay_with_headers_hidden_behind_bare_crs_is_refused(post, admin, conn):
    """Camille's real signed mail to a supplier, the Lease attached, replayed to her +n address with a From, an
    In-Reply-To and a MIME header only Python's parser sees (it ends lines at a bare CR, dkimpy does not)."""
    nid = nudge(admin, post.camille_id)
    sent = signed(post.priv, eml("billing@hosting.example", None))
    boundary = message_from_bytes(sent).get_boundary()
    hidden = (f"X-A: a\rFrom: camille@example.com\rIn-Reply-To: <nudge-{nid}@example.test>\rMIME-Version: 1.0\r"
              f'Content-Type: multipart/mixed; boundary="{boundary}"\r\nX-Pad: x\r\r\n').encode()
    with pytest.raises(smtplib.SMTPDataError) as err:
        post.send(tagged(post.camille, nid), hidden + sent)
    assert err.value.smtp_code == 554 and err.value.smtp_error.decode() == CHECK_FAILED
    assert names(conn) == [] and filed(admin) == []


def test_nudge_reply_to_someone_elses_nudge_refused(post, admin, conn, conn2):
    dana = nudge(admin, post.dana_id)                        # a teammate's
    sam = nudge(admin, post.sam_id, team=2)                  # another team's
    camille = nudge(admin, post.camille_id)
    for to in (tagged(post.camille, dana), tagged(post.camille, sam), tagged(post.sam, camille), tagged(post.dana, camille)):
        assert post.rcpt(to) == 550, to
    assert post.rcpt(tagged(post.camille, camille)) == 250


def test_nudge_reply_older_than_30_days_refused(post, admin):
    assert post.rcpt(tagged(post.camille, nudge(admin, post.camille_id, days=31))) == 550
    assert post.rcpt(tagged(post.camille, nudge(admin, post.camille_id, days=29))) == 250


@pytest.mark.parametrize("row", [{"status": "queued"}, {"status": "failed"}, {"status": "sending"},
                                 {"status": "limited"}, {"email": "filed"}])
def test_only_a_sent_nudge_opens_its_address(post, admin, row):
    assert post.rcpt(tagged(post.camille, nudge(admin, post.camille_id, **row))) == 550


@pytest.mark.parametrize("tag", ["+n999999", "+n0", "+n01", "+n", "+x1", "+n1+n1", "+n" + "9" * 30])
def test_unknown_or_malformed_nudge_tags_are_refused(post, admin, monkeypatch, tag):
    nudge(admin, post.camille_id)
    assert post.rcpt(f"{post.camille}{tag}@{DOMAIN}") == 550
    monkeypatch.setenv("BILLING_ENABLED", "off")             # mail-in for every team: a bad +n still never falls back
    assert post.rcpt(f"{post.camille}{tag}@{DOMAIN}") == 550 and post.rcpt(f"{post.camille}@{DOMAIN}") == 250


def test_nudge_replies_keep_the_daily_count(post, admin):
    nid = nudge(admin, post.camille_id)
    with smtplib.SMTP("127.0.0.1", post.port) as client:
        client.ehlo()
        client.mail("camille@example.com")
        codes = [client.rcpt(tagged(post.camille, nid))[0] for _ in range(2)] + [client.rcpt(f"{post.camille}@{DOMAIN}")[0]]
        codes.append(client.rcpt(tagged(post.camille, nid))[0])
    assert codes == [250, 250, 550, 452]                     # daily_max is 2, counted per address, tags included


def test_nudge_reply_without_attachment_files_nothing(post, admin, conn, capfd):
    nid = nudge(admin, post.camille_id)
    post.send(tagged(post.camille, nid), signed(post.priv, eml(tagged(post.camille, nid), nid, attachments=())))
    assert names(conn) == [] and filed(admin) == []
    assert f"nudge reply without attachment for user {post.camille_id}" in capfd.readouterr().out


def test_an_auto_reply_files_nothing(post, admin, conn):
    nid = nudge(admin, post.camille_id)
    raw = signed(post.priv, eml(tagged(post.camille, nid), nid, headers={"Auto-Submitted": "auto-replied"}))
    post.send(tagged(post.camille, nid), raw)                # 250: an out-of-office must not bounce
    assert names(conn) == [] and filed(admin) == []


def test_signature_image_skipped(post, admin, conn):
    nid = nudge(admin, post.camille_id)
    photo = b"\x89PNG\r\n\x1a\n" + bytes(25_000)             # a pasted photo of a paper is not a signature logo
    post.send(tagged(post.camille, nid), signed(post.priv, eml(tagged(post.camille, nid), nid, inline=[("photo.png", photo)])))
    assert names(conn) == ["Lease_2026.pdf", "photo.png"]    # make_eml's 100-byte logo.png stays out
    assert len(filed(admin)) == 2


def test_a_held_attachment_gets_no_confirmation(post, admin, conn, monkeypatch):
    monkeypatch.setattr("classeur.usage.document_room", lambda conn, team: False)  # the Free month's documents used up
    nid = nudge(admin, post.camille_id)
    post.send(tagged(post.camille, nid), signed(post.priv, eml(tagged(post.camille, nid), nid)))
    assert [(d["filename"], d["status"]) for d in conn.execute("select filename, status from documents")] == \
        [("Lease_2026.pdf", "held")]                         # kept like an upload over the cap
    assert filed(admin) == []                                # but "papertight filed …" would not be true yet


def test_signatures_invites_and_winmail_are_not_filed(post, admin, conn):
    nid = nudge(admin, post.camille_id)
    junk = [("smime.p7s", b"sig", "application/pkcs7-signature"), ("old.p7s", b"sig2", "application/x-pkcs7-signature"),
            ("invite.ics", b"BEGIN:VCALENDAR", "text/calendar"), ("winmail.dat", b"\x78\x9f\x3e\x22", "application/ms-tnef")]
    post.send(tagged(post.camille, nid), signed(post.priv, eml(tagged(post.camille, nid), nid, attachments=LEASE + tuple(junk))))
    assert names(conn) == ["Lease_2026.pdf"] and len(filed(admin)) == 1
    events = [e for e in telemetry_store.export_rows({}, limit=100) if e["event"] == "nudge.reply"]
    assert [e["files"] for e in events] == [1]               # not counted either


def test_a_check_that_times_out_answers_451_and_is_not_counted(post, admin, conn, monkeypatch):
    import time
    monkeypatch.setattr("classeur.mail_in.VERIFY_SECONDS", 0.2)
    monkeypatch.setattr(weekly_reply, "verify", lambda *a, **kw: time.sleep(1) or (True, True))  # a DNS server that hangs
    nid = nudge(admin, post.camille_id)
    raw = signed(post.priv, eml(tagged(post.camille, nid), nid))
    for _ in range(3):                                       # daily_max is 2: a counted 451 would end in 452
        with pytest.raises(smtplib.SMTPDataError) as err:
            post.send(tagged(post.camille, nid), raw)
        assert err.value.smtp_code == 451 and b"try again later" in err.value.smtp_error
    assert names(conn) == [] and filed(admin) == []


def test_weekly_replies_unchanged(rsa_keypair, monkeypatch):
    """The weekly defaults still bind only +w and <weekly-...>; a nudge check binds only +n and <nudge-...>."""
    monkeypatch.setenv("MAIL_IN_DOMAIN", DOMAIN)
    priv, txt = rsa_keypair
    dns = lambda name, **k: txt if name == b"s1._domainkey.example.com." else None  # noqa: E731
    base = "3f9c0a1b2c3d4e5f"
    verify = weekly_reply.verify

    def msg(to, irt="", headers=SIGNED):
        raw = (f"From: camille@example.com\r\nTo: {to}\r\nSubject: Re\r\n{irt}\r\nThanks\r\n").encode()
        return signed(priv, raw, headers)
    to_w, to_n = msg(f"{base}+w7@{DOMAIN}"), msg(f"{base}+n7@{DOMAIN}")
    assert verify(to_w, "camille@example.com", weekly_id=7, expected_local=base, dnsfunc=dns) == (True, True)
    assert verify(to_n, "camille@example.com", weekly_id=7, expected_local=base, dnsfunc=dns) == (False, True)
    assert verify(to_n, "camille@example.com", dnsfunc=dns) == (False, True)  # no id: still only a +w tag binds
    nudge_kw = {"weekly_id": 7, "expected_local": base, "ref_kind": "nudge", "expected_tag": "n", "dnsfunc": dns}
    assert verify(to_n, "camille@example.com", **nudge_kw) == (True, True)  # a signed To holding +n<id> binds too
    assert verify(to_w, "camille@example.com", **nudge_kw) == (False, True)
    unsigned_to = (b"from", b"subject", b"in-reply-to")
    irt_n = msg("x@example.com", "In-Reply-To: <nudge-7@example.test>\r\n", unsigned_to)
    irt_w = msg("x@example.com", "In-Reply-To: <weekly-7@example.test>\r\n", unsigned_to)
    assert verify(irt_n, "camille@example.com", **nudge_kw) == (True, True)
    assert verify(irt_w, "camille@example.com", **nudge_kw) == (False, True)
    assert verify(irt_w, "camille@example.com", weekly_id=7, dnsfunc=dns) == (True, True)
    assert verify(irt_n, "camille@example.com", weekly_id=7, dnsfunc=dns) == (False, True)


def test_parse_local_reads_the_nudge_tag():
    assert weekly_reply.parse_local("3F9C0A1B2C3D4E5F+N12") == ("3f9c0a1b2c3d4e5f", "n", 12)
    assert weekly_reply.parse_local("3f9c0a1b2c3d4e5f+w12") == ("3f9c0a1b2c3d4e5f", "w", 12)
    assert weekly_reply.parse_local("3f9c0a1b2c3d4e5f") == ("3f9c0a1b2c3d4e5f", None, None)
    assert weekly_reply.parse_local("3f9c0a1b2c3d4e5f+n0") is None


def test_a_file_already_in_the_account_gets_no_confirmation(post, admin, conn):
    from classeur.store import add_file
    known, _ = add_file(conn, PDF, "Lease_2026.pdf")         # uploaded earlier: "It's being read now" would be false
    new = ("Quote.pdf", b"%PDF-1.4 quote", "application/pdf")
    nid = nudge(admin, post.camille_id)
    post.send(tagged(post.camille, nid), signed(post.priv, eml(tagged(post.camille, nid), nid, attachments=LEASE + (new,))))
    quote = conn.execute("select id from documents where filename = 'Quote.pdf'").fetchone()["id"]
    assert [r["document_id"] for r in filed(admin)] == [quote] and quote != known


def test_a_reply_whose_thread_holds_resends_own_message_id_binds_by_its_signed_to(post, admin, conn):
    """Resend (SES) replaces our Message-ID: a real reply's In-Reply-To names SES's id, so its signed To binds it."""
    nid = nudge(admin, post.camille_id)
    to = tagged(post.camille, nid)
    ses = "<010201a228dd5e3c-8f1d2c3b-4a5e-4b6c-9d7e-0f1a2b3c4d5e-000000@eu-west-1.amazonses.com>"
    raw = eml(to, None, headers={"In-Reply-To": ses, "References": ses})
    post.send(to, signed(post.priv, raw, headers=(b"from", b"to", b"cc", b"subject", b"in-reply-to", b"references")))
    assert names(conn) == ["Lease_2026.pdf"] and [r["reply_to_id"] for r in filed(admin)] == [nid]


def test_a_fresh_mail_to_the_tagged_address_with_a_signed_to_is_filed(post, admin, conn):
    nid = nudge(admin, post.camille_id)
    post.send(tagged(post.camille, nid), signed(post.priv, eml(tagged(post.camille, nid), None)))
    assert names(conn) == ["Lease_2026.pdf"] and len(filed(admin)) == 1


def test_a_reply_to_a_preview_files_and_gets_its_confirmation(post, admin, conn, monkeypatch):
    from classeur import emails, nudges
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")  # preview is for the owner's team only
    sent = []
    monkeypatch.setattr(emails, "send_logged_with_id", lambda kind, to, subject, *a, **kw: sent.append(
        (subject, kw)) or ("sent", f"re_{len(sent)}"))
    assert nudges.main(["preview", "1a", "--user", str(post.camille_id), "--send"]) == 0
    to = sent[0][1]["reply_to"]
    nid = int(to.partition("+n")[2].partition("@")[0])
    raw = eml(to, None, headers={"In-Reply-To": "<0102019a@eu-west-1.amazonses.com>"})  # SES's id, as Resend sends it
    post.send(to, signed(post.priv, raw))
    assert names(conn) == ["Lease_2026.pdf"] and [r["reply_to_id"] for r in filed(admin)] == [nid]
    monkeypatch.setenv("NUDGE_EMAIL_TEAMS", "1")
    assert nudges.send_due(datetime.now(UTC))["sent"] == 1
    assert sent[-1][0] == "papertight filed Lease_2026.pdf"
