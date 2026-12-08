"""Weekly email replies (and the nudge replies' check): +w/+n tag parsing, DKIM/From verification, auto-reply detection, recording, and processing."""
import asyncio
from datetime import UTC, datetime, timedelta
from email.parser import BytesHeaderParser
import email.utils
import hashlib
from html import escape
import os
import re

import dkim
from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur import accounts, agent, emails, store, telemetry, weekly, weekly_actions
from classeur.agent_tools import ToolResult
from classeur.corrections import ConflictError, CorrectionError, NotFoundError, apply_proposal
from classeur.db import connect, connect_admin
from classeur.readers.mail import POLICY, mail_in_domain, read_eml_bytes

_LOCAL_RE = re.compile(r"^([0-9a-f]{16})(?:\+([wn])([1-9][0-9]{0,17}))?$", re.IGNORECASE)  # 18 digits fit a bigint
_HEADER_SPLIT = re.compile(rb"\r?\n\r?\n")
_BARE_CR = re.compile(rb"\r(?!\n)")
_BARE_LF = re.compile(rb"(?<!\r)\n")
_AUTO_PRECEDENCE = frozenset({"bulk", "auto_reply", "auto-reply", "junk"})
_MAX_AGE = timedelta(days=30)
_NBSP = "\u00a0"

_QUOTE_CUT = (
    re.compile(r"^\s*-{2,}\s*(original message|message d['’]origine)\s*-{2,}\s*$", re.IGNORECASE),
    re.compile(r"^\s*_{10,}\s*$"),
    re.compile(r"^\s*on\b.+\bwrote[\s\u00a0\u202f]*:\s*$", re.IGNORECASE),
    re.compile(r"^\s*le\b.+\ba\s+écrit[\s\u00a0\u202f]*:\s*$", re.IGNORECASE),
)
_QUOTE_START = re.compile(r"^\s*(on|le)\b", re.IGNORECASE)
_QUOTE_END = re.compile(r"(wrote|a\s+écrit)[\s\u00a0\u202f]*:\s*$", re.IGNORECASE)
_OUTLOOK_FROM = re.compile(r"^\s*(from|de)[\s\u00a0\u202f]*:", re.IGNORECASE)
_OUTLOOK_NEXT = re.compile(r"^\s*(sent|date|envoyé|to|à|subject|objet)[\s\u00a0\u202f]*:", re.IGNORECASE)

_WEEKLY_ECHO_MARKERS = (
    "YOUR WEEK",
    "VOTRE SEMAINE",
    "THIS WEEK",
    "MISSING",
    "WAITING TO BE PAID",
    "CETTE SEMAINE",
    "MANQUANTS",
    "MANQUANT",
    "EN ATTENTE DE PAIEMENT",
    "NO LONGER A SUPPLIER",
    "NO LONGER A CLIENT",
    "THERE WASN'T ONE",
    "N’EST PLUS FOURNISSEUR",
    "N'EST PLUS FOURNISSEUR",
    "N’EST PLUS CLIENT",
    "N'EST PLUS CLIENT",
    "PLUS UN FOURNISSEUR",
    "PLUS UN CLIENT",
    "IL N’Y EN AVAIT PAS",
    "IL N'Y EN AVAIT PAS",
    "REPLY WITH THE FILES,",
    "RÉPONDEZ AVEC LES FICHIERS,",
)


def parse_local(local: str) -> tuple[str, str | None, int | None] | None:
    """Parses '<16 hex>', '<16 hex>+w<id>' (a weekly email) or '<16 hex>+n<id>' (a nudge email) into
    (base_local, "w" | "n" | None, id | None), or None if invalid."""
    if not isinstance(local, str):
        return None
    m = _LOCAL_RE.fullmatch(local.strip())
    if not m:
        return None
    if m.group(2) is None:
        return m.group(1).lower(), None, None
    return m.group(1).lower(), m.group(2).lower(), int(m.group(3))


_MAX_HEADER_BYTES = 65_536
_MAX_HEAD_BYTES = 262_144
_MAX_DKIM_SIGNATURES = 5
_ALLOWED_DKIM_ALGS = frozenset((b"rsa-sha256", b"ed25519-sha256"))
_SINGLE_HEADERS = ("message-id", "content-type", "content-transfer-encoding", "mime-version")
_AUTO_APPLY_KINDS = frozenset(("state_fact",))
_UNTRUSTED_READ_TOOLS = frozenset(("open", "search", "sql"))
_CTRL_RE = re.compile(r"[\r\n\x00-\x1f\x7f]")


def _head(raw: bytes) -> bytes | None:
    """The header block: up to the first blank line by dkimpy's split, which is Python's too once no bare CR is left.
    None when it holds line endings RFC 5322 forbids (a bare CR, or a bare LF among CRLF lines): dkimpy ends a line
    only at \\r?\\n, Python's parser also at a bare \\r, so a header hidden behind one would be read by Python (From,
    In-Reply-To, To) but not by the signature check. Such a message never counts as anyone's."""
    m = _HEADER_SPLIT.search(raw)
    head = raw[:m.start()] if m else raw
    if _BARE_CR.search(head) or (b"\r\n" in head and _BARE_LF.search(head)):
        return None
    if len(head) > _MAX_HEAD_BYTES:
        return None
    return head


def _has_oversized_header(head: bytes) -> bool:
    """Rejects messages with any single header exceeding _CappedHeaders's 64 KB limit so dkimpy and Python agree."""
    cur_len = 0
    for line in head.splitlines(keepends=True):
        if line[:1] in (b" ", b"\t"):
            cur_len += len(line)
        else:
            if cur_len > _MAX_HEADER_BYTES:
                return True
            cur_len = len(line)
    return cur_len > _MAX_HEADER_BYTES


def _parse_dkim_tags(raw_value: bytes) -> dict[bytes, bytes]:
    tags: dict[bytes, bytes] = {}
    for part in raw_value.split(b";"):
        k, sep, v = part.partition(b"=")
        if not sep:
            continue
        key = k.strip().lower()
        val = re.sub(rb"\s+", b"", v)
        if key:
            tags[key] = val
    return tags


def _bounded_dns(name: bytes, timeout: int = 2) -> bytes | None:
    """Bounded DNS TXT lookup so slow attacker-controlled nameservers cannot tarpit verification threads."""
    try:
        import dns.resolver
    except ImportError:
        return None
    resolver = dns.resolver.Resolver()
    resolver.timeout = min(2.0, float(timeout))
    resolver.lifetime = min(2.0, float(timeout))
    try:
        answers = resolver.resolve(name.decode("ascii"), "TXT", lifetime=resolver.lifetime)
    except Exception:
        return None
    for rdata in answers:
        if hasattr(rdata, "strings"):
            return b"".join(rdata.strings)
    return None


def _parse_headers(raw: bytes):
    head = _head(raw)
    if head is None:
        raise ValueError("ambiguous line endings in the header block")
    return BytesHeaderParser(policy=POLICY).parsebytes(head)


def _from_address(raw: bytes) -> str:
    """Single lowercased From address from a single From header, or '' when missing or ambiguous."""
    try:
        msg = _parse_headers(raw)
        from_headers = msg.get_all("from", [])
        if len(from_headers) != 1:
            return ""
        addrs = [addr.strip().lower() for _, addr in email.utils.getaddresses(from_headers) if addr.strip()]
    except Exception:
        return ""
    if len(addrs) != 1 or "@" not in addrs[0]:
        return ""
    return addrs[0]


def from_matches(raw: bytes, user_email: str) -> bool:
    addr = _from_address(raw)
    return bool(addr) and addr == user_email.strip().lower()


def _domain_aligned(signing_domain: str, from_domain: str) -> bool:
    sd = signing_domain.strip().lower().rstrip(".")
    fd = from_domain.strip().lower().rstrip(".")
    if not sd or not fd or "." not in sd:
        return False
    return fd == sd or fd.endswith("." + sd)


def _header_targets(msg, header_name: str, weekly_id: int | None, expected_local: str | None, expected_tag: str,
                    expected_domain: str | None = None) -> bool:
    # DKIM signs only the bottom-most copy of a header: a second, prepended copy is unsigned and must not bind
    if len(msg.get_all(header_name, [])) != 1:
        return False
    expected_base = expected_local.strip().lower() if expected_local else None
    domain_req = (expected_domain if expected_domain is not None else mail_in_domain()).strip().lower()
    for _, addr in email.utils.getaddresses(msg.get_all(header_name, [])):
        local, sep, domain = addr.strip().partition("@")
        if not sep:
            continue
        if domain_req and domain.strip().lower() != domain_req:
            continue
        parsed = parse_local(local)
        if parsed is None:
            continue
        base, kind, tag = parsed
        if kind != expected_tag:
            continue
        if weekly_id is not None and tag != weekly_id:
            continue
        if expected_base is not None and base != expected_base:
            continue
        return True
    return False


def _header_references(msg, header_name: str, weekly_id: int | None, ref_kind: str) -> bool:
    if weekly_id is None or len(msg.get_all(header_name, [])) != 1:  # one copy only, as in _header_targets
        return False
    needle = f"<{ref_kind}-{weekly_id}@{emails.message_id_host()}>"
    for val in msg.get_all(header_name, []):
        if needle in str(val).lower():
            return True
    return False


def verify(
    raw: bytes,
    user_email: str,
    *,
    weekly_id: int | None = None,
    expected_local: str | None = None,
    expected_domain: str | None = None,
    ref_kind: str = "weekly",
    expected_tag: str = "w",
    dnsfunc=None,
) -> tuple[bool, bool]:
    """Returns (verified, from_matches). `weekly_id` holds the nudge id when ref_kind="nudge", expected_tag="n".
    Verified requires:
      1. From matches user_email.
      2. Valid DKIM signature without body-length truncation (l=).
      3. Signature covers From and signing domain aligns with From's domain.
      4. Signature binds the message to this email via a signed To/Cc holding the tagged +<expected_tag><id> address,
         or a signed In-Reply-To/References referencing <<ref_kind>-<id>@<host>>. Resend (SES) replaces our
         Message-ID, so a real reply's thread names SES's id and its signed To is what binds it.
      Each binding header must occur exactly once (an unsigned copy can be prepended to a signed message), and the
      header block must have no bare CR (or bare LF among CRLF), so Python and dkimpy read the same headers."""
    head = _head(raw)
    if head is None or _has_oversized_header(head):
        return False, False
    addr = _from_address(raw)
    matched = bool(addr) and addr == user_email.strip().lower()
    if not matched:
        return False, False
    from_domain = addr.rpartition("@")[2]
    try:
        msg = _parse_headers(raw)
        if len(msg.get_all("from", [])) != 1:
            return False, False
        if any(len(msg.get_all(h, [])) > 1 for h in _SINGLE_HEADERS):
            return False, True
        verifier = dkim.DKIM(raw)
        sig_values = [val for name, val in verifier.headers if name.lower() == b"dkim-signature"]
        lookup_dns = dnsfunc if dnsfunc is not None else _bounded_dns
        inspected = 0
        for idx, raw_sig in enumerate(sig_values):
            if inspected >= _MAX_DKIM_SIGNATURES:
                break
            # Pre-filter before any DNS lookup to block weak algorithms, l= truncation, and unaligned DNS tarpits.
            pre_tags = _parse_dkim_tags(raw_sig)
            if b"l" in pre_tags:
                continue
            if pre_tags.get(b"a", b"").lower() not in _ALLOWED_DKIM_ALGS:
                continue
            pre_h = [h.strip().lower() for h in pre_tags.get(b"h", b"").split(b":")]
            if b"from" not in pre_h or not _domain_aligned(pre_tags.get(b"d", b"").decode("ascii", "ignore"), from_domain):
                continue
            inspected += 1
            try:
                ok = verifier.verify(idx=idx, dnsfunc=lookup_dns)
            except Exception:
                continue
            if not ok:
                continue
            fields = getattr(verifier, "signature_fields", None) or {}
            if b"l" in fields or fields.get(b"a", b"").strip().lower() not in _ALLOWED_DKIM_ALGS:
                continue
            sig_d = fields.get(b"d", b"").decode("ascii", "ignore")
            signed_headers = [h.strip().lower() for h in fields.get(b"h", b"").split(b":")]
            if b"from" not in signed_headers or not _domain_aligned(sig_d, from_domain):
                continue
            bound = (
                (b"to" in signed_headers and _header_targets(msg, "to", weekly_id, expected_local, expected_tag, expected_domain))
                or (b"cc" in signed_headers and _header_targets(msg, "cc", weekly_id, expected_local, expected_tag, expected_domain))
                or (b"in-reply-to" in signed_headers and _header_references(msg, "in-reply-to", weekly_id, ref_kind))
                or (b"references" in signed_headers and _header_references(msg, "references", weekly_id, ref_kind))
            )
            if bound:
                return True, True
    except Exception:
        pass
    return False, True


def is_auto_reply(raw: bytes) -> bool:
    """True for out-of-office / bulk / automated messages that must never trigger an agent run or reply."""
    try:
        msg = _parse_headers(raw)
    except Exception:
        return False
    auto_sub = str(msg["Auto-Submitted"] or "").strip().lower()
    if auto_sub and auto_sub != "no":
        return True
    prec = str(msg["Precedence"] or "").strip().lower()
    if prec in _AUTO_PRECEDENCE:
        return True
    for hdr in ("X-Autoreply", "X-Autorespond"):
        val = msg[hdr]
        if val is not None and str(val).strip().lower() != "no":
            return True
    return False


def _message_id(raw: bytes) -> str:
    try:
        msg = _parse_headers(raw)
        mids = msg.get_all("message-id", [])
        dkim_sigs = msg.get_all("dkim-signature", [])
        if dkim_sigs:
            # If DKIM is present without signing Message-ID (or multiple Message-IDs exist), key on the DKIM b= value
            # so prepending a fresh unsigned Message-ID header cannot bypass replay deduplication.
            first_tags = _parse_dkim_tags(str(dkim_sigs[0]).encode("ascii", "ignore"))
            signed_h = [h.strip().lower() for h in first_tags.get(b"h", b"").split(b":")]
            if len(mids) != 1 or b"message-id" not in signed_h:
                sig_b = first_tags.get(b"b", b"")
                if sig_b:
                    return f"<dkim-{hashlib.sha256(sig_b).hexdigest()[:32]}@local>"
        if len(mids) == 1:
            mid = _CTRL_RE.sub("", str(mids[0] or "")).strip()
            if mid:
                return mid[:500]
    except Exception:
        pass
    return f"<sha256-{hashlib.sha256(raw).hexdigest()[:32]}@local>"


def record(
    conn: Connection,
    user: dict,
    weekly_email_id: int,
    document_id: int,
    raw: bytes,
    *,
    verified: bool | None = None,
    from_matches_flag: bool | None = None,
    dnsfunc=None,
    now: datetime | None = None,
) -> int | None:
    """Records a reply in weekly_replies inside the user's team. Returns the new row id, or None on duplicate/unknown email."""
    we = conn.execute(
        "select id, user_id, sent_at, week from weekly_emails where id = %s and status = 'sent'",
        [weekly_email_id],
    ).fetchone()
    if we is None:
        return None

    if verified is None or from_matches_flag is None:
        verified, from_matches_flag = verify(
            raw, user["email"], weekly_id=weekly_email_id, dnsfunc=dnsfunc,
        )

    ref_now = now or datetime.now(UTC)
    sent_at = we["sent_at"]
    if sent_at is None:
        w = we["week"]
        sent_at = datetime(w.year, w.month, w.day, tzinfo=UTC)
    too_old = (ref_now - sent_at) > _MAX_AGE

    if is_auto_reply(raw) or we["user_id"] != user["id"] or too_old:
        status = "ignored"
    else:
        status = "waiting"

    row = conn.execute(
        """insert into weekly_replies (weekly_email_id, document_id, message_id, verified, from_matches, status)
           values (%s, %s, %s, %s, %s, %s)
           on conflict (message_id) do nothing
           returning id""",
        [weekly_email_id, document_id, _message_id(raw), bool(verified), bool(from_matches_flag), status],
    ).fetchone()
    return row["id"] if row is not None else None


def _strip_reply_body(body: str, *, weekly_subject: str | None = None) -> str:
    if not body.strip():
        return ""
    norm_subject = (weekly_subject or "").strip().upper()
    lines = body.splitlines()
    kept: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        upper = stripped.upper()
        if line == "-- " or stripped == "--":
            break
        if any(pat.match(line) for pat in _QUOTE_CUT):
            break
        if _QUOTE_START.match(line):
            # Gmail/Apple Mail attribution lines can wrap across 2 or 3 lines (especially in French).
            if any(i + off < len(lines) and _QUOTE_END.search(lines[i + off]) for off in (1, 2)):
                break
        if _OUTLOOK_FROM.match(line) and i + 1 < len(lines) and _OUTLOOK_NEXT.match(lines[i + 1]):
            break
        if norm_subject and upper == norm_subject:
            break
        if upper in _WEEKLY_ECHO_MARKERS or any(upper.startswith(m) for m in ("REPLY WITH THE FILES,", "RÉPONDEZ AVEC LES FICHIERS,")):
            break
        if stripped.startswith(">"):
            i += 1
            continue
        kept.append(line)
        i += 1
    return "\n".join(kept).strip()


def reply_text(raw: bytes, *, weekly_subject: str | None = None) -> str:
    """Extracts the fresh text written by the person in a reply email, stripping quoted original email blocks."""
    parsed = read_eml_bytes(raw)
    body = "\n\n".join(e.text for e in parsed.elements if e.kind == "email_body")
    return _strip_reply_body(body, weekly_subject=weekly_subject)


def _weekly_context_text(content: dict, subject: str | None) -> str:
    lines: list[str] = [f"Weekly email subject: {subject or 'Your week'}"]
    if content.get("this_week"):
        lines.append("\nTHIS WEEK:")
        for item in content["this_week"]:
            lines.append(f"- [line {item['line']}] {item.get('day', '')} {item.get('title', '')}")
    if content.get("missing"):
        lines.append("\nMISSING:")
        for item in content["missing"]:
            months = ", ".join(item.get("months") or [])
            kind = (item.get("series") or {}).get("kind", "invoice")
            direction = (item.get("series") or {}).get("direction") or ""
            lines.append(f"- [line {item['line']}] {item.get('name', '')} ({kind} {direction}): {months}")
    if content.get("waiting"):
        lines.append("\nWAITING TO BE PAID:")
        for item in content["waiting"]:
            lines.append(f"- {item.get('name', '')} {item.get('amount', '')} {item.get('currency', '')} ({item.get('day', '')})")
    lines.append(
        "\nAct only on what the person newly wrote in their reply. "
        "Use dismiss_missing(line, months) for 'there was no invoice/statement', "
        "mark_done(line) for completed THIS WEEK items, or the standard correction tools (e.g. state_fact with "
        "predicate 'relationship_ended' for former suppliers/clients) after inspecting entities with sql."
    )
    return "\n".join(lines)


def _render_answer(
    lang: str,
    *,
    weekly_subject: str | None,
    files: list[str],
    applied: list[tuple[str, str]],
    notes: list[str],
    pending_actions: list[tuple[str, str]],
    waiting_count: int,
    corrections_url: str,
) -> tuple[str, str, str]:
    lang = "fr" if lang == "fr" else "en"
    base_subj = (weekly_subject or ("Votre semaine" if lang == "fr" else "Your week")).strip()
    subject = base_subj if base_subj.lower().startswith("re:") else f"Re: {base_subj}"
    heading = "C’est noté." if lang == "fr" else "Got it."
    undo_label = "Annuler" if lang == "fr" else "Undo"
    confirm_label = "Confirmer" if lang == "fr" else "Confirm"
    review_label = "Voir dans papertight" if lang == "fr" else "Review in papertight"

    text_lines: list[str] = [heading]
    card: list[str] = [emails._h1(escape(heading), 14)]

    if files:
        if lang == "fr":
            filed_label = f"Classé{_NBSP}: " if len(files) == 1 else f"Classés{_NBSP}: "
        else:
            filed_label = "Filed: "
        filed_text = filed_label + ", ".join(files)
        text_lines.append("  " + filed_text)
        card.append(emails._p(escape(filed_text), "pt-ink", 15, "#0f172a", "margin-bottom:12px;overflow-wrap:anywhere;"))

    rows: list[str] = []
    for summary, undo_href in applied:
        text_lines.append(f"  {summary} ({undo_label}{_NBSP + ':' if lang == 'fr' else ':'} {undo_href})")
        rows.append(weekly._row([(escape(summary), weekly._MID), weekly._action(undo_href, undo_label)]))

    for note in notes:
        text_lines.append("  " + note)
        rows.append(weekly._row([(escape(note), ""), weekly._action(None, "")]))

    for summary, confirm_href in pending_actions:
        text_lines.append(f"  {summary} ({confirm_label}{_NBSP + ':' if lang == 'fr' else ':'} {confirm_href})")
        rows.append(weekly._row([(escape(summary), weekly._MID), weekly._action(confirm_href, confirm_label)]))

    if waiting_count > 0:
        if lang == "fr":
            wait_msg = (
                "1 modification vous attend dans papertight."
                if waiting_count == 1
                else f"{waiting_count} modifications vous attendent dans papertight."
            )
        else:
            wait_msg = (
                "1 change is waiting for you in papertight."
                if waiting_count == 1
                else f"{waiting_count} changes are waiting for you in papertight."
            )
        text_lines.append(f"  {wait_msg} {corrections_url}")
        rows.append(weekly._row([(escape(wait_msg), ""), weekly._action(None, "")], weekly._pill(corrections_url, review_label)))
    if rows:
        card.append(weekly._rows(rows))

    text_lines.append("\npapertight")
    text = "\n".join(text_lines)
    # The inbox shows the subject, then what was done: the heading and the first line under it.
    html = emails.shell(lang, subject, " ".join(" ".join(t.split()) for t in text_lines[:2]), "".join(card), [])
    return subject, text, html


def _build_extra_tools(
    conn: Connection,
    user_id: int,
    content: dict,
    verified: bool,
    lang: str,
    notes: list[str],
    pending_specs: list[tuple[str, dict]],
) -> dict:
    missing_by_line = {int(item["line"]): item for item in (content.get("missing") or []) if "line" in item}
    week_by_line = {int(item["line"]): item for item in (content.get("this_week") or []) if "line" in item}

    dismiss_spec = {
        "type": "function",
        "function": {
            "name": "dismiss_missing",
            "description": "Dismiss missing months on a MISSING line from the weekly email.",
            "parameters": {
                "type": "object",
                "properties": {
                    "line": {"type": "integer", "description": "Line number from MISSING."},
                    "months": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of YYYY-MM months to dismiss; defaults to all listed months on that line.",
                    },
                },
                "required": ["line"],
            },
        },
    }
    done_spec = {
        "type": "function",
        "function": {
            "name": "mark_done",
            "description": "Mark a THIS WEEK line from the weekly email as done.",
            "parameters": {
                "type": "object",
                "properties": {"line": {"type": "integer", "description": "Line number from THIS WEEK."}},
                "required": ["line"],
            },
        },
    }

    def handle_dismiss(args: dict) -> ToolResult:
        line = args.get("line")
        if type(line) is not int or line not in missing_by_line:
            return ToolResult("error: unknown missing line number", "error")
        item = missing_by_line[line]
        allowed = set(item.get("months") or [])
        months = args.get("months") or item.get("months") or []
        if not isinstance(months, list) or not months:
            return ToolResult("error: months must be a non-empty list of YYYY-MM strings", "error")
        chosen = [str(m) for m in months]
        if any(m not in allowed for m in chosen):
            return ToolResult("error: months must be listed on that line", "error")
        months_str = weekly.format_months(chosen, lang)
        if not verified:
            label = (
                f"{item['name']} ({months_str}){_NBSP}: à confirmer comme ignoré."
                if lang == "fr"
                else f"{item['name']} ({months_str}): waiting for your confirmation to mark as not missing."
            )
            pending_specs.append((label, {"do": "dismiss", "series": item["series"], "months": chosen, "name": item["name"]}))
            return ToolResult(f"Queued confirmation link to dismiss line {line}.", f"confirm dismiss line {line}")
        weekly_actions.dismiss_gap(conn, user_id, item["series"], chosen)
        if lang == "fr":
            notes.append(f"{item['name']} ({months_str}){_NBSP}: ignoré.")
        else:
            notes.append(f"{item['name']} ({months_str}): marked as not missing.")
        return ToolResult(f"Dismissed {len(chosen)} month(s) for line {line}.", f"dismiss line {line}")

    def handle_done(args: dict) -> ToolResult:
        line = args.get("line")
        if type(line) is not int or line not in week_by_line:
            return ToolResult("error: unknown this_week line number", "error")
        item = week_by_line[line]
        fact_key = item.get("key")
        if not fact_key:
            return ToolResult("error: this line cannot be marked done", "error")
        title = item.get("title") or ""
        if not verified:
            label = (
                f"{title}{_NBSP}: à confirmer comme fait."
                if lang == "fr"
                else f"{title}: waiting for your confirmation to mark as done."
            )
            pending_specs.append((label, {"do": "done", "fact_key": fact_key, "title": title}))
            return ToolResult(f"Queued confirmation link to mark line {line} done.", f"confirm done line {line}")
        weekly_actions.mark_done(conn, user_id, fact_key)
        if lang == "fr":
            notes.append(f"{title}{_NBSP}: marqué comme fait.")
        else:
            notes.append(f"{title}: marked as done.")
        return ToolResult(f"Marked line {line} as done.", f"done line {line}")

    return {
        "dismiss_missing": (dismiss_spec, handle_dismiss),
        "mark_done": (done_spec, handle_done),
    }


def _claim_next_waiting() -> dict | None:
    """Atomically claims one waiting weekly_replies row as 'processing' in a short committed transaction."""
    with connect_admin() as admin:
        with admin.transaction():
            row = admin.execute(
                """with next_row as (
                     select id from weekly_replies
                      where status = 'waiting'
                      order by id
                      for update skip locked
                      limit 1
                   )
                   update weekly_replies r
                      set status = 'processing'
                     from next_row
                    where r.id = next_row.id
                   returning r.id, r.team_id, r.weekly_email_id, r.document_id, r.message_id, r.verified, r.from_matches"""
            ).fetchone()
            if row is None:
                return None
        we = admin.execute(
            "select id, user_id, subject, content, message_id from weekly_emails where id = %s",
            [row["weekly_email_id"]],
        ).fetchone()
        user = admin.execute(
            "select id, team_id, name, email, lang from users where id = %s",
            [we["user_id"]],
        ).fetchone() if we is not None else None
        sha256 = None
        if row["document_id"] is not None:
            doc = admin.execute("select sha256 from documents where id = %s", [row["document_id"]]).fetchone()
            sha256 = doc["sha256"] if doc is not None else None
        return {"row": row, "we": we, "user": user, "sha256": sha256}


def _read_reply_payload(sha256: str | None, weekly_subject: str | None) -> tuple[list[str], str]:
    if not sha256:
        return [], ""
    path = store.file_path(sha256)
    if not path.exists():
        return [], ""
    parsed = read_eml_bytes(path.read_bytes())
    files = [c.filename for c in parsed.children]
    body = "\n\n".join(e.text for e in parsed.elements if e.kind == "email_body")
    return files, _strip_reply_body(body, weekly_subject=weekly_subject)


def _finalize_proposals_and_tokens(
    team_id: int,
    user_id: int,
    verified: bool,
    proposals: list[dict],
    pending_specs: list[tuple[str, dict]],
    *,
    read_untrusted: bool = False,
) -> tuple[list[int], list[tuple[str, str]], list[int], list[tuple[str, str]]]:
    applied_ids: list[int] = []
    applied_cards: list[tuple[str, str]] = []
    waiting_ids: list[int] = []
    pending_actions: list[tuple[str, str]] = []

    with connect_admin() as admin:
        if proposals:
            with connect(team=team_id) as conn:
                for prop in proposals:
                    # Only auto-apply low-risk state_fact proposals on DKIM-verified replies when no untrusted
                    # documents were retrieved during the turn; high-impact mutations always wait for user review.
                    can_auto = verified and not read_untrusted and prop.get("kind") in _AUTO_APPLY_KINDS
                    if can_auto:
                        try:
                            applied_res = apply_proposal(conn, prop["id"])
                        except (NotFoundError, ConflictError, CorrectionError):
                            continue
                        cid = applied_res["correction_id"]
                        applied_ids.append(cid)
                        undo_tok = weekly_actions.new_action(
                            admin, user_id, {"do": "undo", "correction_id": cid, "summary": prop.get("title", "")},
                        )
                        applied_cards.append((prop.get("title") or "Updated", weekly_actions.action_link(undo_tok)))
                    else:
                        waiting_ids.append(prop["id"])
        for label, action_spec in pending_specs:
            tok = weekly_actions.new_action(admin, user_id, action_spec)
            pending_actions.append((label, weekly_actions.action_link(tok)))

    return applied_ids, applied_cards, waiting_ids, pending_actions


def _write_reply_status(reply_id: int, status: str, result_payload: dict | None = None) -> None:
    with connect_admin() as admin:
        if result_payload is None:
            admin.execute("update weekly_replies set status = %s where id = %s", [status, reply_id])
        else:
            admin.execute(
                "update weekly_replies set status = %s, result = %s where id = %s",
                [status, Jsonb(result_payload), reply_id],
            )


async def process_waiting(now: datetime | None = None, *, llm=None) -> int:
    """Claims waiting weekly_replies rows one at a time ('processing' in a short tx) and handles each idempotently."""
    handled = 0
    today = (now or datetime.now(UTC)).astimezone(UTC).date()

    while True:
        claimed = await asyncio.to_thread(_claim_next_waiting)
        if claimed is None:
            break

        row = claimed["row"]
        we = claimed["we"]
        user = claimed["user"]
        reply_id = row["id"]
        team_id = row["team_id"]

        if we is None or user is None or not row["from_matches"]:
            await asyncio.to_thread(_write_reply_status, reply_id, "ignored", {})
            if user is not None:
                with telemetry.bind({"team_id": team_id, "user_id": user["id"]}):
                    telemetry.record("weekly.reply", verified=False, files=0, applied=0, waiting=0)
            handled += 1
            continue

        lang = "fr" if user["lang"] == "fr" else "en"
        try:
            files, text = await asyncio.to_thread(_read_reply_payload, claimed["sha256"], we["subject"])
            notes: list[str] = []
            pending_specs: list[tuple[str, dict]] = []
            proposals: list[dict] = []
            read_untrusted = False
            agent_error: str | None = None
            allow_corr = os.environ.get("ALLOW_CORRECTIONS", "on").strip().lower() not in ("0", "false", "off", "no")

            if text:
                content = we["content"] or {}
                history = [{"question": "Show me my weekly summary.", "answer": _weekly_context_text(content, we["subject"])}]
                with connect(team=team_id) as conn, telemetry.bind({"team_id": team_id, "user_id": user["id"]}):
                    extra_tools = _build_extra_tools(
                        conn, user["id"], content, bool(row["verified"]), lang, notes, pending_specs,
                    )
                    async for event in agent.answer(
                        text,
                        model=agent.DEFAULT_MODEL,
                        history=history,
                        conn=conn,
                        llm=llm,
                        allow_corrections=allow_corr,
                        today=today,
                        extra_tools=extra_tools,
                        record_content=False,
                    ):
                        if event.get("type") == "step" and event.get("tool") in _UNTRUSTED_READ_TOOLS:
                            read_untrusted = True
                        elif event.get("type") == "proposal" and event.get("proposal"):
                            proposals.append(event["proposal"])
                        elif event.get("type") == "error":
                            agent_error = str(event.get("ending") or "error")

            if agent_error is not None:
                await asyncio.to_thread(_write_reply_status, reply_id, "failed")
                with telemetry.bind({"team_id": team_id, "user_id": user["id"]}):
                    telemetry.record("weekly.reply_error", level="error", error_type=agent_error)
                handled += 1
                continue

            applied_ids, applied_cards, waiting_ids, pending_actions = await asyncio.to_thread(
                _finalize_proposals_and_tokens, team_id, user["id"], bool(row["verified"]), proposals, pending_specs,
                read_untrusted=read_untrusted,
            )

            result_payload: dict = {"files": files, "applied": applied_ids, "waiting": waiting_ids}
            if pending_actions:
                result_payload["confirm_links"] = len(pending_actions)

            if files or applied_ids or waiting_ids or notes or pending_actions:
                ans_subject, ans_text, ans_html = _render_answer(
                    lang,
                    weekly_subject=we["subject"],
                    files=files,
                    applied=applied_cards,
                    notes=notes,
                    pending_actions=pending_actions,
                    waiting_count=len(waiting_ids),
                    corrections_url=accounts.public_url("/corrections"),
                )
                refs = " ".join(x for x in (we["message_id"], row["message_id"]) if x)
                headers = {"In-Reply-To": row["message_id"], "References": refs or row["message_id"]}
                await asyncio.to_thread(
                    emails.send_logged,
                    "weekly_reply",
                    user["email"],
                    ans_subject,
                    ans_text,
                    ans_html,
                    headers=headers,
                )

            await asyncio.to_thread(_write_reply_status, reply_id, "done", result_payload)
            with telemetry.bind({"team_id": team_id, "user_id": user["id"]}):
                telemetry.record(
                    "weekly.reply",
                    verified=bool(row["verified"]),
                    files=len(files),
                    applied=len(applied_ids),
                    waiting=len(waiting_ids) + len(pending_actions),
                )
        except Exception as exc:
            try:
                await asyncio.to_thread(_write_reply_status, reply_id, "failed")
            except Exception:
                pass
            with telemetry.bind({"team_id": team_id, "user_id": user["id"]}):
                telemetry.record("weekly.reply_error", level="error", error_type=type(exc).__name__)
        handled += 1

    return handled
