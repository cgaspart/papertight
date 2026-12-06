"""Sample data for the React app's browser check (web/smoke.mjs) and for trying the demo by hand: one team with a
person who can sign in, an invite nobody used yet, documents in every state a guest can meet, the companies and people
read from them, corrections (one that fits, one that no longer fits) and a correction waiting in the chat.

    python -m tests.seed_demo

Needs DATABASE_URL (the app's login), DATABASE_ADMIN_URL (the superuser's) and DATA_DIR, as the app has them. Run it
again to start over: it first removes the team it made the last time, with its files, and touches no other team.
What the browser check needs (the address, a new random password, ids) is printed and written to
DATA_DIR/demo-seed.json. Everything in it is made up.
"""
import io
import json
import secrets
from datetime import date, timedelta
from email.message import EmailMessage

from PIL import Image, ImageDraw
from psycopg.types.json import Jsonb

from classeur import accounts
from classeur.corrections import apply_proposal, propose_correct_record
from classeur.db import connect, connect_admin
from classeur.identity import save_me
from classeur.resolve import resolve_all
from classeur.store import add_file, data_dir
from tests.helpers import answer_party, make_pdf

EMAIL = "camille@example.com"
ME = {"kind": "company", "name": "Roux Électricité", "aliases": ["Roux Elec"],
      "identifiers": {"siren": "987654321", "vat": "FR45987654321"}}
CAMILLE = {"kind": "person", "name": "Camille Roux", "aliases": [], "identifiers": {"emails": ["camille@roux-elec.example"]}}
LEFEVRE = {"kind": "person", "name": "Mme Lefèvre"}
TILLEULS = {"name": "SCI Les Tilleuls", "identifiers": {"siren": ["444555666"]}}
COMPTOIR = {"name": "Comptoir Électrique du Sud", "identifiers": {"vat": ["FR40111222333"]}}


def answer(kind: str, when: str, summary: str, *, summary_fr: str | None = None, seller=None, buyer=None, gross=None,
           number=None, facts=(), lines=(), bank_currency="EUR"):
    """What the model answers for one document. A `ref` is the position of a line of the document's text."""
    parties = [answer_party(p, role, ref) for p, role, ref in ((seller, "seller", 0), (buyer, "buyer", 1)) if p]
    amounts = gross and {"net": round(gross / 1.2, 2), "tax": round(gross - gross / 1.2, 2), "gross": gross,
                         "currency": "EUR"}
    fact_rows = []
    for item in facts:
        if len(item) == 8:
            s, p, o, title, desc, fr, at, ref = item
            fact_rows.append({"subject": s, "predicate": p, "object": o, "title": title, "description": desc,
                              "fr": fr, "happens_at": at, "ref": ref})
        elif len(item) == 7:
            s, p, o, title, desc, at, ref = item
            fact_rows.append({"subject": s, "predicate": p, "object": o, "title": title, "description": desc,
                              "happens_at": at, "ref": ref})
        else:
            s, p, o, v, at, ref = item
            fact_rows.append({"subject": s, "predicate": p, "object": o, "value": v, "happens_at": at, "ref": ref})
    result = {"type": kind, "occurred_at": when, "summary": summary, "parties": parties, "amounts": amounts,
              "fields": {"number": number} if number else {}, "links": [], "facts": fact_rows,
              "bank_lines": [{"date": d, "amount": a, "currency": bank_currency, "label": label, "ref": ref}
                             for d, a, label, ref in lines]}
    if summary_fr:
        result["summary_fr"] = summary_fr
    return result


def read(conn, name: str, data: bytes, kind: str, texts: list[str], output: dict | None, parent: int | None = None):
    """A stored file as if it had been read: its lines of text and the model's answer about it."""
    doc, _ = add_file(conn, data, name, parent)
    ids = [conn.execute("insert into elements (document_id, kind, text, page) values (%s, 'paragraph', %s, %s) "
                        "returning id", [doc, text, 1 if kind == "pdf" else None]).fetchone()["id"] for text in texts]
    if output:
        for key in ("parties", "facts", "bank_lines"):
            for item in output[key]:
                item["ref"] = ids[item["ref"]] if item["ref"] is not None else None
    conn.execute("update documents set kind = %s, status = 'done', extraction = %s where id = %s",
                 [kind, Jsonb({"model": "seed", "truncated": False, "output": output}) if output else None, doc])
    return doc, ids


def waiting(conn, name: str, data: bytes, kind: str | None, status: str, error: str | None = None) -> int:
    doc, _ = add_file(conn, data, name)
    conn.execute("update documents set kind = %s, status = %s, error = %s where id = %s", [kind, status, error, doc])
    return doc


def pdf(*lines: str) -> bytes:
    return make_pdf(["\n".join(lines).encode("latin-1", "replace").decode("latin-1")])  # the test font is Latin-1


def photo() -> bytes:
    image = Image.new("RGB", (480, 640), "#f4f1ea")
    draw = ImageDraw.Draw(image)
    for row, text in enumerate(["BRICO DU SUD", "Gaine ICTA 20 mm   18,90", "Dominos x50         6,40", "TOTAL  25,30 EUR"]):
        draw.text((40, 60 + row * 44), text, fill="#333333")
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def mail() -> bytes:
    msg = EmailMessage()
    msg["From"], msg["To"] = "Camille Roux <camille@roux-elec.example>", "gestion@sci-tilleuls.example"
    msg["Date"], msg["Subject"] = "Mon, 09 Nov 2026 09:14:00 +0100", "Garage panel, quote attached"
    msg.set_content("Bonjour,\n\nVoici le devis pour le tableau du garage.\n\nCamille Roux")
    return msg.as_bytes()


def seed() -> dict:
    password = secrets.token_urlsafe(12)
    with connect_admin() as admin:
        old = admin.execute("select t.id, t.name from teams t join users u on u.team_id = t.id where u.email = %s",
                            [EMAIL]).fetchone()
        if old:
            accounts.remove(admin, old["id"], typed_name=old["name"])
        user = accounts.accept_invite(admin, accounts.invite(admin, "Camille", EMAIL), password)
        accounts.first_visit_done(admin, user)
        team = admin.execute("select team_id from users where id = %s", [user]).fetchone()["team_id"]
        invite = accounts.invite(admin, "Sam", "sam@example.com", team=team)  # left unused, for the invite screen

    due, soon = date.today() + timedelta(days=26), date.today() + timedelta(days=9)
    # As the app's own login inside the new team, like the tests' `conn`: the row rules keep every other team out.
    with connect(team=team) as conn:
        save_me(conn, [CAMILLE, ME | {"owned_by": "Camille Roux"}])
        us = {"name": ME["name"], "identifiers": {"siren": [ME["identifiers"]["siren"]]}}

        september, _ = read(conn, "Bank statement, September.csv", b"date;label;amount\n2026-09-04;CB TOTAL ENERGIES;-64.10\n",
                            "csv", ["2026-09-04 CB TOTAL ENERGIES -64,10"],
                            answer("bank_statement", "2026-09-30", "September's bank statement.",
                                   summary_fr="Relevé bancaire de septembre.",
                                   lines=[("2026-09-04", -64.10, "CB TOTAL ENERGIES", 0)]))
        supplier, _ = read(conn, "Supplier invoice, cable and fittings.pdf",
                           pdf("Comptoir Electrique du Sud", "Roux Electricite", "Facture FA-88213", "Total TTC 412,80 EUR"),
                           "pdf", ["Comptoir Électrique du Sud, TVA FR40111222333", "Client : Roux Électricité",
                                   "Facture FA-88213 du 06/10/2026", "Câble R2V 3G2,5 et appareillage", "Total TTC 412,80 EUR"],
                           answer("invoice", "2026-10-06", "Cable and fittings from the wholesaler.",
                                  summary_fr="Câble et appareillage fournis par le grossiste.", seller=COMPTOIR,
                                  buyer=us, gross=412.80, number="FA-88213"))
        contract, _ = read(conn, "Maintenance contract, Les Tilleuls.pdf",
                           pdf("Contrat de maintenance", "SCI Les Tilleuls", "Roux Electricite", "Fin : 31/12/2027"),
                           "pdf", ["Roux Électricité, prestataire", "SCI Les Tilleuls, client",
                                   "Contrat de maintenance électrique, signé le 12/09/2026",
                                   "Le contrat prend fin le 31 décembre 2027", "Préavis de trois mois"],
                           answer("contract", "2026-09-12", "Yearly electrical maintenance for the building.",
                                  summary_fr="Maintenance électrique annuelle de l'immeuble.", seller=us,
                                  buyer=TILLEULS, facts=[("SCI Les Tilleuls", "contract_ends", "Roux Électricité",
                                                          "Electrical maintenance contract ends",
                                                          "Yearly building maintenance contract with three months' notice.",
                                                          {"title": "Fin du contrat de maintenance électrique",
                                                           "description": "Contrat annuel de maintenance de l'immeuble avec préavis de trois mois."},
                                                          "2027-12-31", 3)]))
        tilleuls, _ = read(conn, "Invoice 2026-027, SCI Les Tilleuls.pdf",
                           pdf("Roux Electricite", "SCI Les Tilleuls", "Facture 2026-027", "Net a payer 940,00 EUR"),
                           "pdf", ["Roux Électricité, SIREN 987 654 321", "SCI Les Tilleuls", "Facture 2026-027 du 01/09/2026",
                                   "Visite de maintenance annuelle", "Net à payer 940,00 EUR, échéance 30/09/2026"],
                           answer("invoice", "2026-09-01", "The yearly maintenance visit.",
                                  summary_fr="Visite de maintenance annuelle.", seller=us, buyer=TILLEULS,
                                  gross=940.00, number="2026-027"))
        quote, quote_lines = read(conn, "Quote, kitchen rewiring.pdf",
                                  pdf("Roux Electricite", "Mme Lefevre", "Devis 2026-044", "Total TTC 2 208,00 EUR"),
                                  "pdf", ["Roux Électricité", "Mme Lefèvre, 14 rue des Lilas", "Devis n° 2026-044 du 12/10/2026",
                                          "Rénovation électrique, cuisine", "Total TTC 2 208,00 EUR"],
                                  answer("quote", "2026-10-12", "Rewiring a kitchen.",
                                         summary_fr="Rénovation électrique d'une cuisine.", seller=us, buyer=LEFEVRE,
                                         gross=2208.00, number="2026-044",
                                         facts=[("Mme Lefèvre", "quote_valid_until", "Roux Électricité",
                                                 "Kitchen rewiring quote expires",
                                                 "Quote 2026-044 (€2,208.00) can be accepted until then.",
                                                 {"title": "Fin de validité du devis cuisine",
                                                  "description": "Le devis 2026-044 (2 208,00 €) peut être accepté jusqu'à cette date."},
                                                 soon.isoformat(), 2)]))
        invoice, invoice_lines = read(conn, "Invoice 2026-031, Lefèvre.pdf",
                                      pdf("Roux Electricite", "Mme Lefevre", "Facture 2026-031", "Total TTC 2 208,00 EUR"),
                                      "pdf", ["Roux Électricité, SIREN 987 654 321", "Mme Lefèvre, 14 rue des Lilas",
                                              "Facture 2026-031 du 21/10/2026", "Rénovation électrique, cuisine",
                                              "Total TTC 2 208,00 EUR, payable à 30 jours"],
                                      answer("invoice", "2026-10-21", "The kitchen rewiring, invoiced.",
                                             summary_fr="Facturation de la rénovation électrique de la cuisine.", seller=us,
                                             buyer=LEFEVRE, gross=2208.00, number="2026-031",
                                             facts=[("Mme Lefèvre", "payment_due", "Roux Électricité",
                                                     "Invoice 2026-031 due",
                                                     "€2,208.00 due for kitchen rewiring.",
                                                     {"title": "Échéance de la facture 2026-031",
                                                      "description": "2 208,00 € dus pour la rénovation électrique de la cuisine."},
                                                     due.isoformat(), 4)]))
        statement, statement_lines = read(
            conn, "Bank statement, October.csv",
            b"date;label;amount\n2026-10-02;VIR SEPA SCI LES TILLEULS FACT 2026-027;940.00\n"
            b"2026-10-14;PRLV COMPTOIR ELECTRIQUE DU SUD FA-88213;-412.80\n2026-10-19;CB ORANGE PRO;-59.90\n"
            b"2026-10-27;VIR LEFEVRE ACOMPTE CUISINE;250.00\n",
            "csv", ["2026-10-02 VIR SEPA SCI LES TILLEULS FACT 2026-027 940,00",
                    "2026-10-14 PRLV COMPTOIR ELECTRIQUE DU SUD FA-88213 -412,80", "2026-10-19 CB ORANGE PRO -59,90",
                    "2026-10-27 VIR LEFEVRE ACOMPTE CUISINE 250,00"],
            answer("bank_statement", "2026-10-31", "October's bank statement.",
                   summary_fr="Relevé bancaire d'octobre.",
                   lines=[("2026-10-02", 940.00, "VIR SEPA SCI LES TILLEULS FACT 2026-027", 0),
                          ("2026-10-14", -412.80, "PRLV COMPTOIR ELECTRIQUE DU SUD FA-88213", 1),
                          ("2026-10-19", -59.90, "CB ORANGE PRO", 2),
                          ("2026-10-27", 250, "VIR LEFEVRE ACOMPTE CUISINE", 3)]))
        read(conn, "USD account, November.csv",
             b"date;label;amount;currency\n2026-11-04;LEFEVRE SOLDE CUISINE;2100.00;USD\n",
             "csv", ["2026-11-04 LEFEVRE SOLDE CUISINE 2,100.00 USD"],
             answer("bank_statement", "2026-11-30", "November statement for the US dollar account.",
                    summary_fr="Relevé de novembre du compte en dollars américains.",
                    lines=[("2026-11-04", 2100, "LEFEVRE SOLDE CUISINE", 0)], bank_currency="USD"))
        email, _ = read(conn, "Garage panel, quote attached.eml", mail(), "eml",
                        ["From: Camille Roux", "To: gestion@sci-tilleuls.example", "Voici le devis pour le tableau du garage."],
                        answer("email", "2026-11-09", "Sending the quote for the garage panel.",
                               summary_fr="Envoi du devis pour le tableau électrique du garage.", seller=us, buyer=TILLEULS))
        garage, _ = read(conn, "Quote, garage panel.pdf",
                         pdf("Roux Electricite", "SCI Les Tilleuls", "Devis 2026-051", "1 320,00 EUR"),
                         "pdf", ["Roux Électricité", "SCI Les Tilleuls", "Devis n° 2026-051 du 09/11/2026",
                                 "Total TTC 1 320,00 EUR"],
                         answer("quote", "2026-11-09", "A new panel for the garage.",
                                summary_fr="Nouveau tableau électrique pour le garage.", seller=us, buyer=TILLEULS,
                                gross=1320.00, number="2026-051"), parent=email)
        unsupported = waiting(conn, "Site plan.dwg", b"AC1032 a drawing", None, "unsupported")
        failed = waiting(conn, "Scan 0042.pdf", b"%PDF-1.4 cut short", "pdf", "failed", "RuntimeError: the file ends early")
        receipt = waiting(conn, "Receipt, hardware store.png", photo(), "image", "ocr")
        conn.execute("update jobs set status = 'done'")  # nothing here waits for a worker: a started worker leaves it be
        resolve_all(conn)

        def record(doc: int) -> int:
            return conn.execute("select id from records where document_id = %s and type <> 'bank_line'",
                                [doc]).fetchone()["id"]

        # One correction that fits; one whose document then reads differently, so it no longer fits; one still waiting.
        fits = propose_correct_record(conn, record_id=record(contract), occurred_at="2026-09-02",
                                      evidence="The Tilleuls contract was signed on 2 September, not the 12th.")
        apply_proposal(conn, fits["id"])
        stale = propose_correct_record(conn, record_id=record(garage), amount_gross=1230.00,
                                       evidence="The garage quote is 1 230, not 1 320.")
        apply_proposal(conn, stale["id"])
        conn.execute("""update documents set extraction = jsonb_set(extraction, '{output,amounts,gross}', '1350.00')
                        where id = %s""", [garage])
        resolve_all(conn)
        proposal = propose_correct_record(conn, record_id=record(quote), amount_gross=2280.00,
                                          evidence="The kitchen quote should total 2 280, not 2 208.")
        company = conn.execute("select id from entities where name = %s", [COMPTOIR["name"]]).fetchone()["id"]

    return {"email": EMAIL, "password": password, "invite": invite, "proposal": proposal,
            "documents": {"invoice": invoice, "quote": quote, "statement": statement, "contract": contract, "email": email,
                          "receipt": receipt, "failed": failed, "unsupported": unsupported, "september": september,
                          "tilleuls": tilleuls, "supplier": supplier},
            "elements": {"invoice_total": invoice_lines[4], "quote_total": quote_lines[4], "statement_line": statement_lines[0]},
            "company": {"id": company, "name": COMPTOIR["name"]}}


if __name__ == "__main__":
    seeded = seed()
    data_dir().mkdir(parents=True, exist_ok=True)
    (data_dir() / "demo-seed.json").write_text(json.dumps(seeded, indent=2, ensure_ascii=False))
    print(json.dumps(seeded, indent=2, ensure_ascii=False))
