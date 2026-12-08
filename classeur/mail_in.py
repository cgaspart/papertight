"""Receives mail for people's addresses (<users.mail_in>@MAIL_IN_DOMAIN) and files each message like an uploaded .eml."""
import asyncio
import datetime
import os
import re
import resource
import ssl
import subprocess
import sys
import threading
import time
import unicodedata
from email.parser import BytesHeaderParser
from pathlib import Path

from aiosmtpd.controller import Controller
from psycopg.types.json import Jsonb

from classeur import billing, telemetry, weekly_reply
from classeur.accounts import user_for_mail_in
from classeur.db import apply_schema, connect, connect_admin, refuse_default_worker_secrets, set_team
from classeur.readers import detect_kind
from classeur.readers.mail import POLICY, attachments_of, mail_in_domain, read_eml_bytes
from classeur.store import add_file, data_dir

MAX_BYTES = 35 * 1024 * 1024
DAILY_MAX = int(os.environ.get("MAIL_IN_DAILY_MAX", "200"))
MAX_DOCUMENTS = 100
CHECK_SECONDS = 5
VERIFY_SECONDS = 10
LIMIT_BYTES = 512 * 1024 * 1024
MAX_DB_LOOKUPS = 5
MAX_CONCURRENT_DATA = 4
RCPT_PER_IP_MINUTE = 120
RCPT_TRACKED_IPS = 4096
REASONS = {"a mailbox file inside", "too many parts"}
REPLY_UNCHECKED = "554 This reply could not be checked. Upload the file on papertight instead."


def log(text: str) -> None:
    print(f"mail: {text}", flush=True)  # never the subject, sender or address


def filename_for(raw: bytes) -> str:
    """The subject as a file name ("Email" when there is none); never raises."""
    try:
        head = raw[:m.start()] if (m := re.search(rb"\r?\n\r?\n", raw)) else raw  # parse the header block only
        subject = str(BytesHeaderParser(policy=POLICY).parsebytes(head).get("subject") or "")
    except Exception:
        subject = ""
    # category C* includes the lone surrogates that undecodable header bytes become
    subject = "".join(" " if c in "/\\" or unicodedata.category(c).startswith("C") else c for c in subject)
    return (" ".join(subject.split())[:120].strip() or "Email") + ".eml"


def check(raw: bytes) -> str:
    """Runs in the child: reads the message exactly like the parse worker will. "" = may be filed, else the reason."""
    with open("/proc/self/statm") as f:  # the imported libraries already map ~1 GB of address space: the limit is what the reading may add
        limit = int(f.read().split()[0]) * os.sysconf("SC_PAGE_SIZE") + LIMIT_BYTES
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    documents, todo = 0, [raw]  # nothing is written to disk: a killed child must not leave a message behind
    while todo:
        for child in read_eml_bytes(todo.pop()).children:  # only .eml and .mbox readers return children
            kind = detect_kind(child.filename, child.data[:16])
            if kind == "mbox":
                return "a mailbox file inside"
            documents += 1
            if documents > MAX_DOCUMENTS:
                return "too many parts"
            if kind == "eml":
                todo.append(child.data)
    return ""


async def refusal(raw: bytes, seconds: float = CHECK_SECONDS) -> tuple[str, str] | None:
    """(reason, detail for the log) when the message costs too much downstream, None when it may be filed.
    Raises OSError when the child cannot be started (the server's fault, not the message's)."""
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "classeur.mail_in", "--check", stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(raw), seconds)
    except asyncio.TimeoutError:
        return "too slow to read", ""
    except Exception as exc:
        return "unreadable", type(exc).__name__
    finally:  # every exit, a cancelled handler (the sender dropped) included
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    line = out.decode(errors="replace").strip()
    if proc.returncode == 0 and line in REASONS | {""}:
        return (line, "") if line else None
    return "unreadable", f"exit code {proc.returncode}"


class Handler:
    def __init__(self, daily_max: int = DAILY_MAX, check_seconds: float = CHECK_SECONDS):
        self.daily_max, self.check_seconds = daily_max, check_seconds
        self.checking = asyncio.Semaphore(1)  # ponytail: one check at a time; more when mail volume asks for it
        self.db_sem = asyncio.Semaphore(MAX_DB_LOOKUPS)
        self.data_sem = asyncio.Semaphore(MAX_CONCURRENT_DATA)
        # ponytail: in memory, starts over at restart; a table when the count must survive one
        self.counts: dict[tuple[str, datetime.date], int] = {}
        self._last_day: datetime.date | None = None
        self._rcpt_by_ip: dict[str, list[float]] = {}

    def _ip_rcpt_limited(self, session) -> bool:
        peer = getattr(session, "peer", None)
        ip = peer[0] if isinstance(peer, (tuple, list)) and peer else ""
        if not ip or ip in ("127.0.0.1", "::1"):
            return False
        now = time.monotonic()
        cutoff = now - 60.0
        if len(self._rcpt_by_ip) >= RCPT_TRACKED_IPS and ip not in self._rcpt_by_ip:
            self._rcpt_by_ip = {k: [t for t in v if t > cutoff] for k, v in self._rcpt_by_ip.items()}
            self._rcpt_by_ip = {k: v for k, v in self._rcpt_by_ip.items() if v}
            if len(self._rcpt_by_ip) >= RCPT_TRACKED_IPS:
                return True
        times = [t for t in self._rcpt_by_ip.get(ip, ()) if t > cutoff]
        if len(times) >= RCPT_PER_IP_MINUTE:
            self._rcpt_by_ip[ip] = times
            return True
        times.append(now)
        self._rcpt_by_ip[ip] = times
        return False

    def _key(self, address: str) -> tuple[str, datetime.date]:
        today = datetime.datetime.now(datetime.UTC).date()
        if self._last_day != today:
            self.counts = {k: v for k, v in self.counts.items() if k[1] == today}
            self._last_day = today
        return address.lower(), today

    def _refund(self, envelope, addresses=None) -> None:
        reserved: dict[tuple[str, datetime.date], int] = getattr(envelope, "_reserved", {})
        targets = None if addresses is None else {a.lower() for a in addresses}
        for key in list(reserved):
            if targets is not None and key[0] not in targets:
                continue
            count = reserved.pop(key)
            if key in self.counts:
                rem = self.counts[key] - count
                if rem > 0:
                    self.counts[key] = rem
                else:
                    del self.counts[key]

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        if self._ip_rcpt_limited(session):
            log("refused 451, per-IP RCPT rate limit")
            return "451 Too many recipient checks, try again later"
        local, _, domain = address.rpartition("@")
        parsed = weekly_reply.parse_local(local)
        if not domain or domain.lower() != mail_in_domain() or parsed is None:
            log("refused 550")
            return "550 No such address here"
        base_local, tag, tag_id = parsed
        base_addr = f"{base_local}@{domain.lower()}"

        def lookup():
            with connect() as conn:
                found = user_for_mail_in(conn, base_local)
                if found is None:
                    return None
                if tag == "n":  # a reply to a nudge, any plan: only to a nudge sent to this person in the last 30 days
                    set_team(conn, found["team_id"])  # the row rules then hide every other team's nudges too
                    sent = conn.execute("""select 1 from nudge_emails where id = %s and user_id = %s and status = 'sent'
                                           and email <> 'filed' and sent_at > now() - interval '30 days'""",
                                        [tag_id, found["id"]]).fetchone()
                    return found if sent else None
                return found if billing.team_has_mail_in_conn(conn, found["team_id"]) else None
        try:
            async with self.db_sem:
                user = await asyncio.to_thread(lookup)
        except Exception as exc:  # a passing fault must not become a final 5xx that bounces the mail
            log(f"refused 451, lookup failed: {type(exc).__name__}")
            return "451 Temporary problem, try again later"
        if user is None:
            log("refused 550")
            return "550 No such address here"
        key = self._key(base_addr)
        n = self.counts.get(key, 0)
        if n >= self.daily_max:
            log(f"refused 452 for user {user['id']}")
            return "452 Too many messages for this address today, try again tomorrow"
        self.counts[key] = n + 1  # reserved now, so concurrent sessions can't pass the check together; a session that quits after RCPT over-counts by one (the safe side)
        reserved = getattr(envelope, "_reserved", None)
        if reserved is None:
            reserved = envelope._reserved = {}
        reserved[key] = reserved.get(key, 0) + 1
        envelope.rcpt_tos.append(address)
        if tag == "n":  # kept apart from envelope.users: a nudge reply never files the email itself
            envelope.nudges = {**getattr(envelope, "nudges", {}), base_addr: (user, tag_id)}
            return "250 OK"
        envelope.users = {**getattr(envelope, "users", {}), base_addr: user}
        if tag == "w":
            envelope.weekly_tags = {**getattr(envelope, "weekly_tags", {}), base_addr: tag_id}
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        async with self.data_sem:
            return await self._handle_DATA_inner(server, session, envelope)

    async def _handle_DATA_inner(self, server, session, envelope):
        raw, name, failed = envelope.content, filename_for(envelope.content), False
        nudges = getattr(envelope, "nudges", {})
        try:
            async with self.checking:
                refused = await refusal(raw, self.check_seconds)
        except OSError as exc:
            log(f"refused 451, could not start the check: {type(exc).__name__}")
            self._refund(envelope)
            return "451 Could not check the message, try again later"
        if refused:
            reason, detail = refused
            # the reservation made at RCPT stays: refused mail still counts toward the day's cap, which bounds the parsing one address can cause
            ids = [u["id"] for u in getattr(envelope, "users", {}).values()] + [u["id"] for u, _ in nudges.values()]
            log(f"refused 554 for users {ids}, {len(raw)} bytes: {reason}{', ' + detail if detail else ''}")
            return f"554 This message cannot be filed: {reason}. Upload its files on papertight instead."
        # Nudge replies are checked before anything is filed, so a 554 means nothing was.
        auto, replies = bool(nudges) and weekly_reply.is_auto_reply(raw), {}
        for address, (user, nudge_id) in nudges.items():
            if auto:  # 250 and nothing filed: an out-of-office must not bounce
                log(f"nudge reply for user {user['id']}: an auto-reply, nothing filed")
                continue
            try:
                verified, _ = await asyncio.wait_for(asyncio.to_thread(
                    weekly_reply.verify, raw, user["email"], weekly_id=nudge_id,
                    expected_local=address.partition("@")[0], ref_kind="nudge", expected_tag="n"), VERIFY_SECONDS)
            except TimeoutError:  # a slow DNS answer is not a bad reply: nothing is filed yet, so every slot goes back
                log(f"refused 451 for user {user['id']}: nudge reply {nudge_id} check timed out")
                self._refund(envelope)
                return "451 Could not check the message, try again later"
            if not verified:  # the reservation stays, like any refused message
                log(f"refused 554 for user {user['id']}: nudge reply {nudge_id} not verified")
                return REPLY_UNCHECKED
            replies[address] = (user, nudge_id)
        weekly_tags = getattr(envelope, "weekly_tags", {})
        for address, user in getattr(envelope, "users", {}).items():
            weekly_id = weekly_tags.get(address)
            base_local = address.partition("@")[0]
            verified = from_matches_flag = None
            if weekly_id is not None:
                try:
                    verified, from_matches_flag = await asyncio.wait_for(
                        asyncio.to_thread(
                            weekly_reply.verify, raw, user["email"],
                            weekly_id=weekly_id, expected_local=base_local,
                        ),
                        VERIFY_SECONDS,
                    )
                except TimeoutError:
                    verified = False
                    from_matches_flag = weekly_reply.from_matches(raw, user["email"])
            try:
                reply_state = await asyncio.to_thread(
                    self._file, user, raw, name, weekly_id, verified, from_matches_flag,
                )
            except Exception as exc:
                failed = True
                log(f"refused 451, could not save for user {user['id']}: {type(exc).__name__}")
                self._refund(envelope, {address})
                continue
            log(f"filed for user {user['id']}, {len(raw)} bytes")
            if reply_state is not None:
                log(f"weekly reply for user {user['id']}: {reply_state}")
        for address, (user, nudge_id) in replies.items():
            try:
                files = await asyncio.to_thread(self._file_reply, user, raw, nudge_id)
            except Exception as exc:
                failed = True
                log(f"refused 451, could not save for user {user['id']}: {type(exc).__name__}")
                self._refund(envelope, {address})
                continue
            log(f"nudge reply {nudge_id} for user {user['id']}: {files} files filed" if files
                else f"nudge reply without attachment for user {user['id']}")
        return "451 Could not save the message, try again later" if failed else "250 Message filed"

    @staticmethod
    def _file(user: dict, raw: bytes, name: str, weekly_id: int | None = None,
              verified: bool | None = None, from_matches_flag: bool | None = None) -> str | None:
        # ponytail: a connection per message; a pool when mail volume asks for it
        with connect(team=user["team_id"]) as conn, telemetry.bind({"team_id": user["team_id"], "user_id": user["id"]}):
            document_id, created = add_file(conn, raw, name)
            telemetry.record("mail.received", document_id=document_id, bytes=len(raw), created=created)
            if weekly_id is not None:
                # Tag the document directly from the SMTP +w envelope so Memory A skips extraction even when To/Cc omit +w.
                conn.execute(
                    "update documents set parsed = coalesce(parsed, '{}'::jsonb) || %s where id = %s",
                    [Jsonb({"weekly_reply": weekly_id}), document_id],
                )
                reply_id = weekly_reply.record(
                    conn, user, weekly_id, document_id, raw,
                    verified=verified, from_matches_flag=from_matches_flag,
                )
                return "recorded" if reply_id is not None else "skipped"
            return None

    @staticmethod
    def _file_reply(user: dict, raw: bytes, nudge_id: int) -> int:
        """Files a nudge reply's attachments, never the email itself (any plan: add_file applies the Free cap), and
        queues a `filed` row per new document read now (none for one held over the cap or already in the account);
        the send loop mails one confirmation per reply. All in one transaction, so it never sees half a reply.
        Returns how many attachments there were."""
        files = attachments_of(raw)
        with (connect(team=user["team_id"]) as conn, conn.transaction(),
              telemetry.bind({"team_id": user["team_id"], "user_id": user["id"]})):
            for child in files:
                document_id, created = add_file(conn, child.data, child.filename)
                if not created or conn.execute("select status from documents where id = %s",
                                               [document_id]).fetchone()["status"] == "held":
                    continue
                conn.execute("""insert into nudge_emails (user_id, email, dedupe_key, document_id, reply_to_id, status)
                                values (%s, 'filed', %s, %s, %s, 'queued') on conflict (user_id, dedupe_key) do nothing""",
                             [user["id"], f"filed:{document_id}", document_id, nudge_id])
            telemetry.record("nudge.reply", files=len(files))
        return len(files)


def tls_context(directory: Path, host: str) -> ssl.SSLContext:
    cert_env = os.environ.get("MAIL_IN_TLS_CERT", "").strip()
    key_env = os.environ.get("MAIL_IN_TLS_KEY", "").strip()
    if cert_env and key_env:
        crt, key = Path(cert_env), Path(key_env)
    else:
        # Self-signed fallback when no CA certificate is configured via MAIL_IN_TLS_CERT / MAIL_IN_TLS_KEY.
        key, crt = directory / "tls.key", directory / "tls.crt"
        if not (key.exists() and crt.exists()):
            directory.mkdir(parents=True, exist_ok=True)
            prev_umask = os.umask(0o077)
            try:
                subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                                "-subj", f"/CN={host}", "-keyout", str(key), "-out", str(crt)],
                               check=True, capture_output=True)
            finally:
                os.umask(prev_umask)
            key.chmod(0o600)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(crt, key)
    return context


def serve(port: int, *, host: str = "0.0.0.0", daily_max: int = DAILY_MAX, max_bytes: int = MAX_BYTES,
          check_seconds: float = CHECK_SECONDS) -> Controller:
    domain = mail_in_domain() or "localhost"
    controller = Controller(Handler(daily_max, check_seconds), hostname=host, port=port, server_hostname=domain,
                            tls_context=tls_context(data_dir() / "mail", domain), data_size_limit=max_bytes,
                            command_call_limit={"RCPT": 50})
    controller.start()
    return controller


def main() -> None:
    if sys.argv[1:] == ["--check"]:  # the child process of refusal()
        try:
            print(check(sys.stdin.buffer.read()))
        except Exception:
            print("unreadable")
        return
    if not mail_in_domain():
        raise SystemExit("MAIL_IN_DOMAIN is not set")
    refuse_default_worker_secrets()
    if os.environ.get("DATABASE_ADMIN_URL"):
        with connect_admin() as admin:
            apply_schema(admin)
    port = int(os.environ.get("MAIL_IN_PORT", "25"))
    serve(port)
    log(f"receiving for @{mail_in_domain()} on port {port}")
    threading.Event().wait()


if __name__ == "__main__":
    main()
