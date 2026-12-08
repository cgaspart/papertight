import io
import secrets
import threading
from contextlib import contextmanager
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fpdf import FPDF
from psycopg.types.json import Jsonb
from pypdf import PdfReader, PdfWriter

from classeur.worker import handle_next, process_parse_job

CALL = {"call_id": "c_8841", "started_at": "2026-11-18T14:02:00+01:00", "duration_s": 754,
        "participants": [{"name": "Me"}, {"name": "Jason Martin", "phone": "+33 6 12 34 56 78"}],
        "transcript": [{"t": "00:11:52", "speaker": "Jason Martin", "text": "Call me back next Tuesday."}]}


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def process_all(conn) -> None:
    while handle_next(conn, "parse", process_parse_job, "test"):
        pass


def make_eml(subject="Devis refonte", body="Bonjour,\n\nOn peut faire jeudi ?\n\nJason", html=None,
             attachments=(("devis.pdf", b"%PDF-1.4 devis", "application/pdf"),), inline_logo=True,
             headers=None, to="me@example.com", cc=None) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Jason Martin <jason@lumen-studio.fr>"
    if to is not None:
        msg["To"] = to
    if cc is not None:
        msg["Cc"] = cc
    msg["Date"] = "Fri, 20 Nov 2026 09:14:00 +0100"
    msg["Subject"] = subject
    if html:
        msg.set_content(html, subtype="html")
    else:
        msg.set_content(body)
    if inline_logo:  # 100 bytes, like a signature logo
        msg.add_attachment(b"\x89PNG\r\n\x1a\n" + bytes(92), maintype="image", subtype="png",
                           filename="logo.png", disposition="inline")
    for name, data, mime in attachments:
        maintype, subtype = mime.split("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    for name, value in (headers or {}).items():
        msg[name] = value
    return msg.as_bytes()


def make_pdf(pages: list[str | None]) -> bytes:
    """One page per entry; None makes a page with no text layer, like a scan."""
    pdf = FPDF()
    pdf.set_font("helvetica", size=12)
    for text in pages:
        pdf.add_page()
        if text:
            pdf.multi_cell(0, 10, text)
    return bytes(pdf.output())


def png_of(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


@contextmanager
def serve(status: int, body: bytes):
    """Yields the URL of a local server that answers every request with this status and body."""
    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = answer

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()


def attach(pdf: bytes, name: str, data: bytes) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf)))
    writer.add_attachment(name, data)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


CII_XML = b"""<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
  xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
  xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100">
  <rsm:ExchangedDocument><ram:ID>F-2026-0142</ram:ID><ram:TypeCode>380</ram:TypeCode>
    <ram:IssueDateTime><udt:DateTimeString format="102">20261003</udt:DateTimeString></ram:IssueDateTime>
  </rsm:ExchangedDocument>
  <rsm:SupplyChainTradeTransaction>
    <ram:ApplicableHeaderTradeAgreement>
      <ram:SellerTradeParty><ram:Name>ACME SAS</ram:Name>
        <ram:SpecifiedLegalOrganization><ram:ID schemeID="0002">123456789</ram:ID></ram:SpecifiedLegalOrganization>
        <ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">FR12123456789</ram:ID></ram:SpecifiedTaxRegistration>
      </ram:SellerTradeParty>
      <ram:BuyerTradeParty><ram:Name>Lumen Studio</ram:Name></ram:BuyerTradeParty>
    </ram:ApplicableHeaderTradeAgreement>
    <ram:ApplicableHeaderTradeSettlement><ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>
      <ram:SpecifiedTradePaymentTerms><ram:DueDateDateTime>
        <udt:DateTimeString format="102">20261102</udt:DateTimeString></ram:DueDateDateTime></ram:SpecifiedTradePaymentTerms>
      <ram:SpecifiedTradeSettlementHeaderMonetarySummation>
        <ram:TaxBasisTotalAmount>250.00</ram:TaxBasisTotalAmount><ram:TaxTotalAmount currencyID="EUR">50.00</ram:TaxTotalAmount>
        <ram:GrandTotalAmount>300.00</ram:GrandTotalAmount><ram:DuePayableAmount>300.00</ram:DuePayableAmount>
      </ram:SpecifiedTradeSettlementHeaderMonetarySummation>
    </ram:ApplicableHeaderTradeSettlement>
  </rsm:SupplyChainTradeTransaction>
</rsm:CrossIndustryInvoice>
"""


# Stored model answers, for resolution and the pages (made-up values).
ME = [{"kind": "company", "name": "Atelier Exemple SARL", "aliases": [],
       "identifiers": {"siren": "987654321", "vat": "FR45987654321"}}]
NO_IDS = {"siren": [], "eik": [], "vat": [], "iban": [], "emails": [], "phones": [], "domains": []}


def doc_with(conn, *texts, filename="facture-117.pdf", kind="pdf", parsed=None, page: int | None = 1) -> int:
    doc = conn.execute("insert into documents (sha256, filename, kind, parsed) values (%s, %s, %s, %s) returning id",
                       [secrets.token_hex(8), filename, kind, Jsonb(parsed) if parsed is not None else None]
                       ).fetchone()["id"]
    for text in texts:
        conn.execute("insert into elements (document_id, kind, text, page) values (%s, 'paragraph', %s, %s)",
                     [doc, text, page])
    return doc


def extracted(conn, output, truncated=False, *, filename="doc.pdf") -> int:
    """A document with 5 elements whose stored extraction is `output`."""
    doc = conn.execute(
        "insert into documents (sha256, filename, kind, status, extraction) values (%s, %s, 'pdf', 'done', %s) "
        "returning id",
        [secrets.token_hex(8), filename, Jsonb({"model": "qwen3.8-27b", "reasoning": "off", "truncated": truncated,
                                                "usage": None, "output": output})]).fetchone()["id"]
    for n in range(1, 6):
        conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', %s)", [doc, f"line {n}"])
    return doc


def answer_party(p: dict, role: str, ref: int | None) -> dict:
    return {"name": p["name"], "kind": p.get("kind", "company"), "role": role, "ref": ref,
            "identifiers": {**NO_IDS, **p.get("identifiers", {})}}


def invoice_answer(seller: dict, buyer: dict, gross=1234.56, currency="EUR", number="F-2026-117", when="2026-11-20",
                   net=1028.80, tax=205.76) -> dict:
    return {"type": "invoice", "occurred_at": when, "summary": "An invoice.",
            "parties": [answer_party(seller, "seller", 2), answer_party(buyer, "buyer", 3)],
            "amounts": {"net": net, "tax": tax, "gross": gross, "currency": currency},
            "fields": {"number": number},
            "facts": [{"subject": seller["name"], "predicate": "payment_due", "object": buyer["name"], "value": "due",
                       "happens_at": "2026-12-15", "ref": 5}],
            "links": [], "bank_lines": []}


def eval_row(conn, **cols) -> int:
    """One eval_runs row (phase 6), with defaults for every required column; pass `pass` as **{"pass": n}."""
    row = {"run": "r", "pass": 1, "question_id": 1, "memory": "a", "model": "deepseek", "commit": "c",
           "key_sha256": "k", "ending": "answered", "answer": "a"} | cols
    names = ", ".join(f'"{k}"' for k in row)
    values = ", ".join(f"%({k})s" for k in row)
    return conn.execute(f"insert into eval_runs ({names}) values ({values}) returning id", row).fetchone()["id"]
