import asyncio
import os
import base64
import smtplib
import socket
import ssl
import time
from email import message_from_bytes
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from classeur.mail_in import filename_for, main, refusal, serve, tls_context
from tests.helpers import make_eml, process_all


@pytest.fixture
def post(conn, conn2, admin, data_dir, monkeypatch, request):
    """A receiver on a free local port; Camille is in team 1 and Sam in team 2. send(to, raw) raises smtplib's error."""
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    who = {name: admin.execute("insert into users (team_id, name, email) values (%s, %s, %s) returning mail_in",
                               [team, name, f"{name}@example.com"]).fetchone()["mail_in"] + "@in.example.test"
           for name, team in (("camille", 1), ("sam", 2))}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = serve(port, host="127.0.0.1", daily_max=2, max_bytes=200_000, check_seconds=getattr(request, "param", 5))

    def send(to, raw=None, tls=False):
        with smtplib.SMTP("127.0.0.1", port) as client:
            if tls:
                client.starttls(context=ssl._create_unverified_context())
            return client.sendmail("supplier@example.com", to, raw or make_eml())
    try:
        yield SimpleNamespace(send=send, port=port, server=server, **who)
    finally:
        server.stop()


def names(c):
    return [d["filename"] for d in c.execute("select filename from documents where parent_id is null order by id")]


def test_a_message_is_filed_in_its_person_team_only(post, conn, conn2):
    post.send(post.camille.upper())                      # addresses are not case-sensitive
    assert names(conn) == ["Devis refonte.eml"] and names(conn2) == []
    process_all(conn)                                    # then it is read like any upload: the attachment is filed
    assert conn.execute("select count(*) as n from documents where filename = 'devis.pdf'").fetchone()["n"] == 1


def test_unknown_addresses_are_refused(post, conn, conn2):
    for to in ("0000000000000000@in.example.test", post.camille.replace("in.example.test", "other.example"),
               "postmaster@in.example.test"):
        with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
            post.send(to)
        assert refused.value.recipients[to][0] == 550
    assert names(conn) == [] and names(conn2) == []


def test_mail_in_can_be_limited_to_some_teams(post, conn, conn2, monkeypatch):
    monkeypatch.setenv("MAIL_IN_TEAMS", "1")
    with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
        post.send(post.sam)
    assert refused.value.recipients[post.sam][0] == 550
    post.send(post.camille)
    assert names(conn) == ["Devis refonte.eml"] and names(conn2) == []


def test_one_message_to_two_people_goes_to_both_teams(post, conn, conn2):
    post.send([post.camille, post.sam])
    assert names(conn) == names(conn2) == ["Devis refonte.eml"]


def test_the_same_message_again_is_not_filed_twice(post, conn):
    raw = make_eml()                                     # make_eml's MIME boundary is random: one message, sent twice
    post.send(post.camille, raw)
    post.send(post.camille, raw)                         # a retry by the sending server: answered 250 again
    assert names(conn) == ["Devis refonte.eml"]


def test_the_daily_count_asks_to_try_later(post, conn):
    post.send(post.camille, make_eml(subject="one"))
    post.send(post.camille, make_eml(subject="two"))
    with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
        post.send(post.camille, make_eml(subject="three"))
    assert refused.value.recipients[post.camille][0] == 452 and names(conn) == ["one.eml", "two.eml"]
    post.send(post.sam, make_eml(subject="three"))       # counted per address


def test_a_reservation_is_held_between_rcpt_and_data(post, conn):
    with smtplib.SMTP("127.0.0.1", post.port) as first, smtplib.SMTP("127.0.0.1", post.port) as second:
        for client in (first, second):
            client.ehlo()
            client.mail("supplier@example.com")
        first.rcpt(post.camille)                         # RCPT done, DATA not yet: the count is already held
        assert first.docmd("RCPT", f"TO:<{post.camille}>")[0] == 250   # daily_max is 2: its own second slot
        assert second.rcpt(post.camille)[0] == 452


def test_a_failed_save_answers_451_and_is_not_counted(post, conn, monkeypatch):
    with monkeypatch.context() as broken:                # never monkeypatch.undo(): it would undo the fixtures' settings
        broken.setattr("classeur.mail_in.add_file", Mock(side_effect=OSError("disk full")))
        for _ in range(3):                               # more tries than the daily count of 2
            with pytest.raises(smtplib.SMTPDataError) as failed:
                post.send(post.camille)
            assert failed.value.smtp_code == 451
    post.send(post.camille)
    assert names(conn) == ["Devis refonte.eml"]


def test_a_message_over_the_size_limit_is_refused(post, conn):
    with pytest.raises(smtplib.SMTPException) as refused:
        post.send(post.camille, make_eml(body="x" * 300_000))
    assert "552" in str(refused.value) and names(conn) == []


def test_encryption_is_offered_and_the_key_is_private(post, conn, data_dir):
    post.send(post.camille, tls=True)
    key = data_dir / "mail" / "tls.key"
    assert names(conn) == ["Devis refonte.eml"] and key.stat().st_mode & 0o777 == 0o600
    made = key.stat().st_mtime_ns
    tls_context(data_dir / "mail", "in.example.test")  # a restart reuses the certificate
    assert key.stat().st_mtime_ns == made


@pytest.mark.parametrize("raw,name", [
    (b"Subject: Fwd: Facture 11/2026\r\n\r\nx", "Fwd: Facture 11 2026.eml"),
    (b"Subject: =?utf-8?q?Re=C3=A7u?=\r\n\r\nx", "Reçu.eml"),
    (b"From: a@b.example\r\n\r\nx", "Email.eml"),
    (b"Subject:    \r\n\r\nx", "Email.eml"),
    (b"Subject: =?utf-8?b?!!!?=\r\n\r\nx", None),         # a broken encoding: any name, no exception
    (b"Subject: caf\xe9 \x00\\..\\x\r\n\r\nx", None),
    (b"no headers at all", "Email.eml"),
])
def test_filename_for(raw, name):
    got = filename_for(raw)
    assert got.endswith(".eml") and "/" not in got and "\\" not in got and "\x00" not in got
    assert name is None or got == name


def test_a_long_subject_is_cut():
    assert len(filename_for(b"Subject: " + b"a" * 300 + b"\r\n\r\nx")) == 124     # 120 + ".eml"


def test_a_huge_subject_is_cut_before_it_is_parsed():
    started = time.monotonic()
    got = filename_for(b"Subject: " + b"=?utf-8?q?aaaaaaaa?= " * 14_000 + b"\r\n\r\nx")   # about 300 KB
    assert got.endswith(".eml") and len(got) <= 124 and time.monotonic() - started < 2


def test_a_database_error_while_looking_up_answers_451(post, conn, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr("classeur.mail_in.user_for_mail_in", Mock(side_effect=RuntimeError("db host secret")))
        with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
            post.send(post.camille)
    answer = refused.value.recipients[post.camille]
    assert answer[0] == 451 and b"secret" not in answer[1]
    assert names(conn) == []


def test_main_refuses_to_start_when_mail_in_is_off(monkeypatch):
    monkeypatch.delenv("MAIL_IN_DOMAIN", raising=False)
    with pytest.raises(SystemExit):
        main()


def _crlf(raw):  # aiosmtpd wants CRLF lines once a message is large
    return raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def _forward(inner):  # a real "forward as attachment": the inner message is a part, not base64 text
    outer = message_from_bytes(make_eml(attachments=()))
    outer.attach(message_from_bytes(inner))
    return outer.as_bytes()


def _txt(n):
    return [(f"n{i}.txt", str(i).encode(), "text/plain") for i in range(n)]


_MBOX = "".join(f"From x\nSubject: m{i}\n\nbody {i}\n" for i in range(5)).encode()


def _outer(part_headers: bytes, payload: bytes, content_type=b"multipart/mixed; boundary=BB") -> bytes:
    return (b"From: a@b.c\nTo: me@example.com\nSubject: hi\nMIME-Version: 1.0\nContent-Type: " + content_type + b"\n\n"
            b"--BB\nContent-Type: text/plain\n\nhello\n--BB\n" + part_headers + b"\n" + payload + b"\n--BB--\n")


def _many(content_type, n=150):
    parts = "".join(f"--B\nContent-Type: text/plain\nContent-Disposition: attachment; filename=\"n{i}.txt\"\n\n{i}\n" for i in range(n))
    return (f"From: a@b.c\nSubject: hi\nMIME-Version: 1.0\nContent-Type: {content_type}\n\n--B\nContent-Type: text/plain\n\nbody\n"
            + parts + "--B--\n").encode()


_BYPASSES = {
    "101 documents": make_eml(attachments=_txt(101)),
    "mbox attachment": make_eml(attachments=[("old.mbox", _MBOX, "text/plain")]),
    "a: rfc822 wrapper named x.mbox": _outer(b"Content-Type: message/rfc822\nContent-Disposition: attachment; filename=\"x.mbox\"\n",
                                             b"From: c@d.e\nSubject: inner\n\n" + _MBOX),
    "b: encoded filename": _outer(b"Content-Type: text/plain\nContent-Disposition: attachment; filename=\"=?utf-8?q?x.mbox?=\"\n", _MBOX),
    "c: encoded boundary": _many('multipart/mixed; boundary="=?utf-8?q?B?="'),
    "c: commented boundary": _many("multipart/mixed; boundary=(c)B"),
    "d: commented transfer encoding": _outer(b"Content-Type: application/octet-stream\nContent-Disposition: attachment; filename=x.mbox\n"
                                             b"Content-Transfer-Encoding: base64 (c)\n", b"%PDFA" + base64.encodebytes(b"\n" + _MBOX)),
}


@pytest.mark.parametrize("raw", _BYPASSES.values(), ids=_BYPASSES.keys())
def test_costly_messages_are_refused_with_554(post, conn, raw):
    with pytest.raises(smtplib.SMTPDataError) as err:
        post.send(post.camille, _crlf(raw))
    assert err.value.smtp_code == 554 and names(conn) == []


_FILED = {
    "exactly 100 attachments": make_eml(attachments=_txt(100)),  # the small inline logo is not a document
    "forward as attachment": _forward(make_eml()),
    "an old.eml with 2 attachments of its own": make_eml(attachments=[("old.eml", make_eml(attachments=_txt(2)), "application/octet-stream")]),
    "raw UTF-8 in subject and filename": ("From: Jérôme <j@b.c>\nTo: me@example.com\nSubject: Facture café\nMIME-Version: 1.0\n"
                                          "Content-Type: multipart/mixed; boundary=B\n\n--B\nContent-Type: text/plain; charset=utf-8\n"
                                          "Content-Transfer-Encoding: 8bit\n\nBonjour\n--B\nContent-Type: application/pdf\n"
                                          "Content-Disposition: attachment; filename=\"facture-été.pdf\"\n"
                                          "Content-Transfer-Encoding: base64\n\nJVBERi0xLjQK\n--B--\n").encode(),
}


@pytest.mark.parametrize("raw", _FILED.values(), ids=_FILED.keys())
def test_ordinary_messages_are_filed(post, conn, raw):
    post.send(post.camille, _crlf(raw))
    assert len(names(conn)) == 1


@pytest.mark.parametrize("post", [1], indirect=True)
def test_a_slow_message_is_refused_and_the_receiver_goes_on(post, conn):
    slow = b"From: a@b.c\nTo: " + b"\n ".join([b"(a)" * 300] * 57) + b"\nSubject: slow\n\nhi\n"   # comment-laden header: the reader is quadratic in it
    with pytest.raises(smtplib.SMTPDataError) as err:
        post.send(post.camille, _crlf(slow))
    assert err.value.smtp_code == 554 and b"too slow to read" in err.value.smtp_error and names(conn) == []
    post.server.handler.check_seconds = 30  # a cold child alone can take over a second on a slow CI runner
    post.send(post.camille)
    assert len(names(conn)) == 1


def _children():
    out = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[1] == str(os.getpid()):
                out.append(pid)
        except OSError:
            pass
    return out


@pytest.mark.parametrize("post", [30], indirect=True)
def test_the_check_child_is_killed_when_the_sender_drops(post):
    comments = b"\n ".join([b"(a)" * 300] * 57)  # about 4 s each to read: well over the 3 s polled below
    slow = _crlf(b"From: a@b.c\nTo: " + comments + b"\nCc: " + comments + b"\nSubject: slow\n\nhi\n")
    s = socket.create_connection(("127.0.0.1", post.port))
    f = s.makefile("rb")

    def cmd(c):
        s.sendall(c + b"\r\n")
        line = f.readline()
        while line[3:4] == b"-":
            line = f.readline()
    f.readline()
    for c in (b"EHLO x", b"MAIL FROM:<a@b.c>", b"RCPT TO:<" + post.camille.encode() + b">", b"DATA"):
        cmd(c)
    s.sendall(slow + b"\r\n.\r\n")
    for _ in range(50):  # the child is running now
        if _children():
            break
        time.sleep(0.1)
    assert _children()
    f.close()  # makefile() keeps the socket open until it is closed too
    s.close()
    for _ in range(30):
        if not _children():
            break
        time.sleep(0.1)
    assert _children() == []


def test_a_check_that_cannot_start_answers_451_and_is_not_counted(post, conn, monkeypatch):
    monkeypatch.setattr("classeur.mail_in.sys.executable", "/nonexistent/python")
    for _ in range(3):  # daily_max is 2: a counted refusal would end in 452
        with pytest.raises(smtplib.SMTPDataError) as err:
            post.send(post.camille)
        assert err.value.smtp_code == 451
    assert names(conn) == []


def test_refusal_unit():
    assert asyncio.run(refusal(make_eml())) is None
