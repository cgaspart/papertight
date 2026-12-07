import json

from classeur import mail_out


def test_no_key_sends_nothing(monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setattr(mail_out.urllib.request, "urlopen", lambda *a, **k: 1 / 0)
    assert mail_out.configured() is False
    assert mail_out.send("a@example.com", "s", "t") is None


def test_send_posts_one_message(monkeypatch):
    seen = {}

    class Answer:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return b'{"id": "abc"}'

    def urlopen(req, timeout):
        seen["req"] = req
        return Answer()

    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("MAIL_FROM", "papertight <hello@example.test>")
    monkeypatch.setenv("MAIL_REPLY_TO", "support@example.test")
    monkeypatch.setattr(mail_out.urllib.request, "urlopen", urlopen)
    assert mail_out.send("a@example.com", "Hi", "Hello") == "abc"
    req = seen["req"]
    assert req.full_url == "https://api.resend.com/emails"
    assert req.get_header("Authorization") == "Bearer re_test"
    assert req.get_header("User-agent") == "papertight"
    assert json.loads(req.data) == {"from": "papertight <hello@example.test>", "to": ["a@example.com"],
                                     "subject": "Hi", "text": "Hello", "reply_to": "support@example.test"}


def test_reply_to_and_headers_reach_resend(monkeypatch):
    seen = {}

    class Answer:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return b'{"id": "def"}'

    def urlopen(req, timeout):
        seen["req"] = req
        return Answer()

    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setattr(mail_out.urllib.request, "urlopen", urlopen)
    out = mail_out.send(
        "a@example.com", "Your week", "Plain", "<p>HTML</p>",
        reply_to="a+w1@in.example",
        headers={"List-Unsubscribe": "<https://x/api/w/t>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
    )
    assert out == "def"
    body = json.loads(seen["req"].data)
    assert body["reply_to"] == "a+w1@in.example"
    assert body["headers"]["List-Unsubscribe"] == "<https://x/api/w/t>"
    assert body["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_a_rate_limited_send_is_tried_once_more(monkeypatch):
    import io
    import urllib.error

    class Answer:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return b'{"id": "abc"}'

    calls, naps = [], []

    def urlopen(req, timeout):
        calls.append(req)
        if len(calls) == 1:  # Resend's "too many requests", seconds to wait in Retry-After
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "1"}, io.BytesIO(b""))
        return Answer()

    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setattr(mail_out.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(mail_out.time, "sleep", naps.append)
    assert mail_out.send("a@example.com", "Hi", "Hello") == "abc"
    assert len(calls) == 2 and naps == [1.0]


def test_smtp_transport_sends_when_smtp_host_is_set(monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=15):
            self.host, self.port = host, port
            self.tls = False
            self.logged_in = None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def ehlo(self):
            pass

        def starttls(self, context=None):
            self.tls = True

        def login(self, user, password):
            self.logged_in = (user, password)

        def send_message(self, msg):
            sent.append((self.host, self.port, self.tls, self.logged_in, msg))

    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "mailer")
    monkeypatch.setenv("SMTP_PASS", "secret")
    monkeypatch.setenv("MAIL_FROM", "papertight <no-reply@example.test>")
    monkeypatch.setattr(mail_out.smtplib, "SMTP", FakeSMTP)
    assert mail_out.configured() is True
    delivery = mail_out.send("a@example.com", "Hi", "Plain text", "<p>HTML</p>", headers={"Message-ID": "<m1@example.test>"})
    assert delivery == "<m1@example.test>"
    assert len(sent) == 1
    host, port, tls, creds, msg = sent[0]
    assert (host, port, tls, creds) == ("smtp.example.test", 587, True, ("mailer", "secret"))
    assert msg["From"] == "papertight <no-reply@example.test>" and msg["To"] == "a@example.com"


def test_smtp_transport_adds_date_and_message_id_when_missing(monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=15):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def ehlo(self):
            pass

        def starttls(self, context=None):
            pass

        def send_message(self, msg):
            sent.append(msg)

    for var in ("RESEND_API_KEY", "SMTP_USER", "MAIL_IN_DOMAIN", "APP_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("PUBLIC_HOSTS", "docs.example.test")
    monkeypatch.setattr(mail_out.smtplib, "SMTP", FakeSMTP)
    delivery = mail_out.send("a@example.com", "Invite", "Plain text")
    msg = sent[0]
    assert msg["Date"] and msg["Message-ID"].endswith("@docs.example.test>")
    assert delivery == msg["Message-ID"]
