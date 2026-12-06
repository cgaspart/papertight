import email
import email.headerregistry
import email.policy
import email.utils
import mailbox
import os
import re
from collections.abc import Iterator
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path

from classeur.readers import Child, Element, ReadResult, decode_text, paragraphs

_BLOCKS = {"p", "div", "tr", "li", "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5", "h6"}
_HEADERS = {"from": "From", "to": "To", "cc": "Cc", "date": "Date", "subject": "Subject",
            "message_id": "Message-ID", "in_reply_to": "In-Reply-To", "references": "References"}
_LOGO_MAX_BYTES = 20_000  # inline images smaller than this are signature logos, not documents
_FORWARD = re.compile(r"^\s*(fwd?|tr|wg|rv|enc|i|doorst)\s*:", re.IGNORECASE)
# parts a reply carries that are not documents: S/MIME signatures, invites, Outlook's winmail.dat
_REPLY_JUNK = frozenset({"application/pkcs7-signature", "application/x-pkcs7-signature", "text/calendar",
                         "application/ms-tnef", "application/vnd.ms-tnef"})
_WEEKLY_TAG = re.compile(r"^[0-9a-f]{16}\+w([1-9][0-9]*)$", re.IGNORECASE)


class _CappedHeaders(email.headerregistry.HeaderRegistry):
    def __call__(self, name, value):
        # ponytail: cuts any header value past 64 KB (no real header is that long); the parser is quadratic in it
        return super().__call__(name, value[:65536])


POLICY = email.policy.default.clone(header_factory=_CappedHeaders())


def mail_in_domain() -> str:
    """The domain people's mail-in addresses live on; "" when mail-in is off."""
    return os.environ.get("MAIL_IN_DOMAIN", "").strip().lower()


def mail_in_team(team_id: int) -> bool:
    """Whether a team may use mail-in: MAIL_IN_TEAMS lists team ids ("1,4"); empty means every team."""
    teams = os.environ.get("MAIL_IN_TEAMS", "").replace(",", " ").split()
    return not teams or str(team_id) in teams


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0
        self.cells = 0  # cells seen in the current table row

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("td", "th"):  # keep "Total HT | 250,00 €" apart: receipts arrive as HTML tables
            if self.cells:
                self.parts.append(" | ")
            self.cells += 1
        elif tag in _BLOCKS:
            self.parts.append("\n\n")
            if tag == "tr":
                self.cells = 0
        elif tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)
        elif tag in _BLOCKS:
            self.parts.append("\n\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextParser()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).split("\n"))  # split() also eats \xa0
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _text_of(part: EmailMessage) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError):  # unknown or wrong charset
        return decode_text(part.get_payload(decode=True) or b"")


def _as_text(part: EmailMessage) -> str:
    text = _text_of(part)
    return html_to_text(text) if part.get_content_subtype() == "html" else text


def _leaves(part: EmailMessage, in_alternative: bool = False):
    """Every leaf part in order, and whether it sits inside a multipart/alternative. Attached emails stay whole."""
    if part.get_content_type() == "message/rfc822" or not part.is_multipart():
        yield part, in_alternative
        return
    inside = in_alternative or part.get_content_type() == "multipart/alternative"
    for sub in part.iter_parts():
        yield from _leaves(sub, inside)


def _body_and_children(msg: EmailMessage, skip: frozenset[str] = frozenset()) -> tuple[list[str], list[Child]]:
    # Walks the whole tree: iter_attachments() returns nothing under multipart/alternative, where
    # Apple Mail puts the attachments of rich-text messages.
    body = msg.get_body(preferencelist=("plain", "html"))
    texts = [_as_text(body)] if body is not None else []
    children = []
    for n, (part, in_alternative) in enumerate(_leaves(msg), 1):
        if part is body or part.get_content_type() in skip:
            continue
        if part.get_content_type() == "message/rfc822":  # a forwarded email
            children.append(Child(part.get_filename() or "forwarded.eml", part.get_content().as_bytes()))
            continue
        if part.get_content_type() in ("text/plain", "text/html") and not part.get_filename() \
                and part.get_content_disposition() != "attachment":
            if not in_alternative:
                texts.append(_as_text(part))  # text written after an attachment (Apple Mail, plain text)
            continue  # otherwise another rendering of the body
        data = part.get_payload(decode=True) or b""
        if part.get_content_maintype() == "image" and part.get_content_disposition() == "inline" \
                and len(data) < _LOGO_MAX_BYTES:
            continue
        children.append(Child(part.get_filename() or f"attachment-{n}", data))
    return texts, children


def attachments_of(raw: bytes) -> list[Child]:
    """The files a reply carries: its attachments as reading it would file them, without small inline images
    (signature logos), signatures, invites or winmail.dat."""
    return _body_and_children(email.message_from_bytes(raw, policy=POLICY), _REPLY_JUNK)[1]


def read_eml(path: Path) -> ReadResult:
    return read_eml_bytes(path.read_bytes())


def read_eml_bytes(data: bytes) -> ReadResult:
    msg = email.message_from_bytes(data, policy=POLICY)
    headers = {key: str(msg[name]) if msg[name] is not None else None for key, name in _HEADERS.items()}

    # The person's own mail-in address never reaches the model: it is left out of To and Cc.
    domain, dropped, parts, weekly_reply_id = mail_in_domain(), False, {}, None
    for name in ("From", "To", "Cc", "Date", "Subject"):
        value = msg[name]
        if value is None:
            continue
        if domain and name in ("To", "Cc"):
            addresses = getattr(value, "addresses", ())
            kept = []
            for a in addresses:
                spec = a.addr_spec.lower()
                if spec.endswith("@" + domain):
                    local = spec.rpartition("@")[0]
                    if weekly_reply_id is None and (m := _WEEKLY_TAG.fullmatch(local)):
                        weekly_reply_id = int(m.group(1))
                else:
                    kept.append(a)
            if len(kept) < len(addresses):
                dropped, value = True, ", ".join(str(a) for a in kept)
                if not value:
                    continue
        parts[name] = value
    # A hand-forward (nothing else in To/Cc, a forward subject) reads as the original: no header line.
    forwarded = dropped and "To" not in parts and "Cc" not in parts and _FORWARD.match(str(msg["Subject"] or ""))
    shown = "" if forwarded else " | ".join(f"{name}: {value}" for name, value in parts.items())
    elements = [Element("email_header", shown, locator={"part": "headers"})] if shown else []
    texts, children = _body_and_children(msg)
    elements += [Element("email_body", block, locator={"part": "body", "paragraph": n})
                 for n, (_, block) in enumerate(paragraphs("\n\n".join(texts)), 1)]

    try:
        date = email.utils.parsedate_to_datetime(headers["date"]).isoformat() if headers["date"] else None
    except (TypeError, ValueError):
        date = None
    bulk = msg["List-Unsubscribe"] is not None or str(msg["Precedence"] or "").strip().lower() in {"bulk", "list", "junk"}
    parsed_meta: dict = {"headers": headers, "date": date, "bulk": bulk}
    if weekly_reply_id is not None:
        parsed_meta["weekly_reply"] = weekly_reply_id
    return ReadResult(
        method="email",
        elements=elements,
        parsed=parsed_meta,
        children=children,
    )


def _messages(path: Path) -> Iterator[Child]:
    box = mailbox.mbox(path, create=False)
    try:
        for i, key in enumerate(box.iterkeys(), 1):
            yield Child(f"{i:05d}.eml", box.get_bytes(key))  # raw bytes, without the mbox "From " line
    finally:
        box.close()


def read_mbox(path: Path) -> ReadResult:
    # Messages are yielded one at a time: a Gmail export can be several GB.
    box = mailbox.mbox(path, create=False)
    count = len(box)
    box.close()
    return ReadResult(method="mbox", parsed={"messages": count}, children=_messages(path))
