"""Excel files the chat makes from a team's own data: the expense reconciliation and the P&L from invoices.

The model only picks the report and the dates (make_xlsx). Everything else is this code: it reads every number from
the database as classeur_app inside the team (the row rules apply; the model's agent_a views would hide the bank lines
two statements share and the evidence that no longer applies), in one snapshot, and writes the workbook with
XlsxWriter with document text always written as text, so "=HYPERLINK(...)" read off an invoice never becomes a
formula. The few formulas are this code's own, each saved with its value.

A file is kept KEEP_DAYS, then removed (purge_expired, from the parse worker's tick, and on download). Deleting a
document removes the files made from it (purge_for_documents, from store.delete_document). Free gets FREE_FILES files
for the life of the team: the rows stay when the bytes go, so deleting a file never gives one back. Asking again for
the same report on the same dates while nothing changed returns the same file and costs nothing.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import tempfile
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import xlsxwriter
from psycopg import Connection
from psycopg.types.json import Jsonb
from xlsxwriter.utility import quote_sheetname, xl_col_to_name, xl_rowcol_to_cell

from classeur import billing, telemetry, usage

KEEP_DAYS = 30
FREE_FILES = 2
FORMAT_VERSION = 6       # bump when workbook layout changes so cached files rebuild
MAX_ROWS = 50_000        # rows in one sheet; Excel takes 1,048,576, but past this the chat should narrow the dates
MAX_MONTHS = 60          # columns of the P&L
STALE_BUILD = timedelta(minutes=10)  # a 'building' row older than this was a crash: it no longer takes a place
EXPORT_LOCK = 4246       # with a team id: one export reservation at a time per team
REPORTS = ("expenses", "pnl", "reconciliation", "statements")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ZIP = "application/zip"
MAX_ZIP_DOCUMENTS = 500
ID = re.compile(r"[0-9a-f]{32}")
CURRENCY = re.compile(r"[A-Z]{3}")
READING = ("queued", "parsing", "ocr", "extracting", "held")
CENT = Decimal("0.005")
MAX_BANK_FEE = Decimal("250")
_BANK_FEE_RE = re.compile(
    r"(?:\b(?:bank\s+fee|wire\s+fee|transfer\s+fee|monthly\s+fee|account\s+fee|card\s+fee|"
    r"service\s+charge|foreign\s+transaction\s+fee|fx\s+fee|frais\s+bancaires?|frais\s+de\s+tenue|"
    r"cotisation\s+carte|commission\s+d['’]intervention|agios)\b|"
    r"месечна\s+такса|такса\s+за\s+превод|такса\s+credit|банкова\s+такса)",
    re.I,
)


def is_bank_fee(label: str | None, amount: Decimal | None) -> bool:
    """True for routine bank charges where no supplier invoice is expected."""
    if not label or amount is None or abs(amount) > MAX_BANK_FEE:
        return False
    return bool(_BANK_FEE_RE.search(label))


class ExportError(Exception):
    """What the model tells the user, as it is."""


def exports_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "data")) / "exports"


def export_path(export_id: str) -> Path:
    if not ID.fullmatch(export_id):
        raise ValueError("not an export id")
    return exports_dir() / f"{export_id}.xlsx"


# Words. The workbook speaks the user's language; numbers and dates are Excel's own formats.

WORDS = {
    "en": {
        "expenses_title": "Expense reconciliation", "register_title": "Expense register", "pnl_title": "P&L from invoices", "total_col": "Total",
        "st_title": "P&L across properties", "st_portfolio": "Portfolio", "st_data": "Data",
        "st_properties": "Properties", "st_line": "Line", "st_column": "Column", "st_version": "Version",
        "st_property": "Property", "st_workbook": "Workbook", "st_sheet": "Sheet", "st_cell": "Cell",
        "st_lines": "Lines", "st_months": "Months", "st_versions": "Versions", "st_rate": "rate: not added up",
        "st_note": "Read from the income statement in each workbook you uploaded: every number is the cell's own "
                   "value (Data shows which cell). Portfolio adds the properties up with formulas; rates such as "
                   "ADR, occupancy or RevPAR are not added up.",
        "st_no_statement": "No income statement found", "st_partial": "Line not in every property",
        "st_currency": "Currency to check", "st_in": "in {n} of {total} properties",
        "st_currency_detail": "The workbooks say \"{cur}\": check that every property reports in the same "
                              "currency before reading the totals.",
        "summary": "Summary", "expenses": "Expenses", "bank": "Bank debits", "allocations": "Allocations",
        "exceptions": "Exceptions", "checks": "Checks", "sources": "Sources", "pnl": "P&L", "lines": "Lines",
        "period": "Period", "made": "Made", "to": "to", "colon": ": ", "sep": "; ",
        "no_bank": "No bank statement in Papertight covers this period, so payments can't be checked. Upload the "
                   "statements for these dates and ask again for a full reconciliation.",
        "still_reading": "{n} documents are still being read: they may add rows. Ask again once they are done.",
        "pnl_note": "Built from your invoices, receipts and credit notes only, net of tax when the tax was read. "
                    "Salaries, bank fees and anything with no invoice are not in it. Taxes you can't reclaim "
                    "(foreign VAT, travel taxes and fees) are left out of this view: ask for it with taxes included.",
        "pnl_note_gross": "Built from your invoices, receipts and credit notes only, taxes included (what was paid). "
                          "Salaries, bank fees and anything with no invoice are not in it.",
        "currency": "Currency", "count": "Invoices and receipts", "net": "Net", "tax": "Tax", "gross": "Gross",
        "credit_notes": "Credit notes", "total": "Total after credit notes", "paid": "Paid by {to}",
        "open": "No payment found", "debits": "Bank debits", "matched": "Matched to invoices",
        "unmatched": "Not matched to an invoice",
        "date": "Date", "type": "Type", "number": "Number", "supplier": "Supplier", "counterparty": "Counterparty",
        "file_no": "File #", "document": "Document", "status": "Status", "label": "Bank label",
        "amount": "Amount", "allocated": "Matched amount", "remaining": "Not matched",
        "invoice_date": "Invoice date", "invoice_amount": "Invoice amount", "bank_date": "Bank date",
        "bank_amount": "Bank amount", "allocated_bank": "Matched (bank currency)",
        "allocated_invoice": "Matched (invoice currency)", "confirmed": "Confirmed by you", "yes": "yes", "no": "no",
        "kind": "What", "detail": "Detail", "check": "Check", "expected": "Expected", "found": "Found",
        "result": "Result",
        "invoice": "invoice", "receipt": "receipt", "credit_note": "credit note",
        "x_open": "No payment found", "x_partial": "Part paid", "x_over": "Paid more than the invoice",
        "x_bank": "Bank debit with no invoice", "x_dup": "Possible duplicate", "x_amount": "Amount not read",
        "x_nodate": "No date read (in no period)", "x_stale": "Payment link no longer matches",
        "x_copy": "Same bank line on two statements, counted once", "x_reading": "Still being read",
        "x_sum": "Net + tax differs from gross", "x_gross": "No tax split: gross used",
        "x_nodir": "Not known if sent or received (not counted)", "x_nocompany": "No company read (not counted)",
        "company": "Company", "trace_title": "How this was made",
        "suggested": "Suggested matches", "fits": "What fits", "likely": "Confidence", "open_amount": "Still open",
        "s_high": "likely", "s_medium": "possible", "s_same": "same amount", "s_close": "close amount ({pct}%)",
        "s_part": "part payment ({paid} of {total})", "s_fx": "other currency", "s_ref": "same code {code}",
        "s_name": "name in the bank label", "s_label_amount": "{amount} {currency} on the bank label",
        "s_other_co": "paid from {line_co}'s account, in {inv_co}'s name",
        "s_generic_day": "same day (label does not name supplier)",
        "s_generic_near": "within {days}d (label does not name supplier)",
        "s_rival": "another payment fits this invoice better",
        "s_note_one": "1 suggested match to check on the Suggested matches tab. "
                      "It is not counted as paid until you confirm it in Papertight.",
        "s_note": "{n} suggested matches to check on the Suggested matches tab. "
                  "They are not counted as paid until you confirm them in Papertight.",
        "see_suggested": "see Suggested matches",
        "trace_note": "Made by Papertight's AI with the code below, from your documents as read on {day}. Check the "
                      "totals before you rely on them.",
        "c_rows": "Rows read = rows written", "c_paid": "Paid + no payment found = gross ({c})",
        "c_bank": "Matched + not matched = bank debits ({c})", "c_sum": "Rows where net + tax differs from gross",
        "revenue": "Revenue", "costs": "Expenses", "result_row": "Result", "month": "Month", "side": "Side",
        "net_used": "Amount used", "basis": "Basis", "basis_net": "net", "basis_calc": "gross - tax",
        "basis_gross": "gross (no tax read)", "basis_paid": "gross (taxes included)",
        "basis_mismatch": "gross (net + tax don't add up)", "no_name": "(no name read)", "pass": "PASS", "fail": "FAIL",
        "dup_detail": "Same supplier, amount and {what} as row {row}", "dup_number": "number", "dup_day": "date",
        "footer": "", "footer_url": "",
        "recon_title": "Monthly reconciliation", "sales": "Sales", "client": "Client", "bank_lines": "Bank lines",
        "direction": "Direction", "credit": "Credit", "debit": "Debit", "collected": "Collected by {to}",
        "owed": "Still owed", "credits": "Bank credits", "bank_fees": "Bank fees", "missing_invoice": "Missing invoice",
        "opening_bal": "Opening balance", "closing_bal": "Statement closing", "expected_closing": "Expected closing",
        "other_dates_bal": "Other dates on statement", "net_movement": "Net movement", "variance": "Variance", "tieout": "Bank statement tie-out",
        "money_in": "Money in (sales)", "money_out": "Money out (expenses)", "bal_missing": "Balances not printed",
        "stat_matched": "Matched", "stat_matched_fx": "Matched (FX)", "stat_partial": "Partial",
        "stat_suggested": "Suggested", "stat_open": "Open", "stat_paid": "Paid", "stat_collected": "Collected",
        "stat_bank_fee": "Bank fee", "stat_missing": "Missing document",
        "x_bank_fee": "Bank fee (no invoice expected)", "x_net_gt_gross": "Net exceeds gross (check discount)",
        "x_stmt_issue": "Bank statement needs review",
        "c_sales_rows": "Sales rows read = rows written", "c_exp_rows": "Expense rows read = rows written",
        "c_collected": "Collected + still owed = sales gross ({c})",
        "c_credits": "Matched + not matched = bank credits ({c})",
        "c_tieout": "Opening + credits - debits = closing ({c})",
        "c_net_gt_gross": "Rows where net exceeds gross",
    },
    "fr": {
        "expenses_title": "Rapprochement des dépenses", "register_title": "Registre des dépenses",
        "pnl_title": "Compte de résultat (factures)", "total_col": "Total",
        "st_title": "Résultat par établissement", "st_portfolio": "Portefeuille", "st_data": "Données",
        "st_properties": "Établissements", "st_line": "Ligne", "st_column": "Colonne", "st_version": "Version",
        "st_property": "Établissement", "st_workbook": "Classeur", "st_sheet": "Feuille", "st_cell": "Cellule",
        "st_lines": "Lignes", "st_months": "Mois", "st_versions": "Versions", "st_rate": "taux : non additionné",
        "st_note": "Lu dans le compte de résultat de chaque classeur que vous avez ajouté : chaque nombre est la "
                   "valeur de sa cellule (Données indique laquelle). Portefeuille additionne les établissements par "
                   "formules ; les taux comme le prix moyen, l’occupation ou le RevPAR ne sont pas additionnés.",
        "st_no_statement": "Aucun compte de résultat trouvé", "st_partial": "Ligne absente de certains établissements",
        "st_currency": "Devise à vérifier", "st_in": "dans {n} établissements sur {total}",
        "st_currency_detail": "Les classeurs indiquent « {cur} » : vérifiez que tous les établissements sont dans "
                              "la même devise avant de lire les totaux.",
        "summary": "Résumé", "expenses": "Dépenses", "bank": "Débits bancaires", "allocations": "Rapprochements",
        "exceptions": "Anomalies", "checks": "Contrôles", "sources": "Sources", "pnl": "Résultat", "lines": "Lignes",
        "period": "Période", "made": "Créé le", "to": "au", "colon": "\u00a0: ", "sep": "\u00a0; ",
        "no_bank": "Aucun relevé bancaire dans Papertight ne couvre cette période : les paiements ne peuvent pas être "
                   "vérifiés. Ajoutez les relevés de ces dates et redemandez un rapprochement complet.",
        "still_reading": "{n} documents sont encore en lecture : ils peuvent ajouter des lignes. Redemandez une fois "
                         "la lecture terminée.",
        "pnl_note": "Construit uniquement à partir de vos factures, reçus et avoirs, hors taxes quand la TVA a été lue. "
                    "Salaires, frais bancaires et tout ce qui n’a pas de facture n’y figurent pas. Les taxes non "
                    "récupérables (TVA étrangère, taxes et frais de voyage) sont exclues de cette vue : demandez-la "
                    "taxes comprises.",
        "pnl_note_gross": "Construit uniquement à partir de vos factures, reçus et avoirs, taxes comprises (ce qui a "
                          "été payé). Salaires, frais bancaires et tout ce qui n’a pas de facture n’y figurent pas.",
        "currency": "Devise", "count": "Factures et reçus", "net": "HT", "tax": "TVA", "gross": "TTC",
        "credit_notes": "Avoirs", "total": "Total après avoirs", "paid": "Payé au {to}",
        "open": "Aucun paiement trouvé", "debits": "Débits bancaires", "matched": "Rapprochés de factures",
        "unmatched": "Sans facture",
        "date": "Date", "type": "Type", "number": "Numéro", "supplier": "Fournisseur", "counterparty": "Tiers",
        "file_no": "Fichier n°", "document": "Document", "status": "Statut", "label": "Libellé bancaire",
        "amount": "Montant", "allocated": "Montant rapproché", "remaining": "Non rapproché",
        "invoice_date": "Date facture", "invoice_amount": "Montant facture", "bank_date": "Date banque",
        "bank_amount": "Montant banque", "allocated_bank": "Rapproché (devise banque)",
        "allocated_invoice": "Rapproché (devise facture)", "confirmed": "Confirmé par vous", "yes": "oui",
        "no": "non", "kind": "Quoi", "detail": "Détail", "check": "Contrôle", "expected": "Attendu",
        "found": "Trouvé", "result": "Résultat",
        "invoice": "facture", "receipt": "reçu", "credit_note": "avoir",
        "x_open": "Aucun paiement trouvé", "x_partial": "Payé en partie", "x_over": "Payé plus que la facture",
        "x_bank": "Débit bancaire sans facture", "x_dup": "Doublon possible", "x_amount": "Montant non lu",
        "x_nodate": "Date non lue (hors période)", "x_stale": "Le paiement confirmé ne correspond plus",
        "x_copy": "Même ligne sur deux relevés, comptée une fois", "x_reading": "Encore en lecture",
        "x_sum": "HT + TVA différent du TTC", "x_gross": "TVA non lue : TTC utilisé",
        "x_nodir": "Envoyé ou reçu inconnu (non compté)", "x_nocompany": "Société non lue (non comptée)",
        "company": "Société", "trace_title": "Comment ce fichier a été fait",
        "suggested": "Rapprochements suggérés", "fits": "Ce qui concorde", "likely": "Confiance",
        "open_amount": "Reste dû", "s_high": "probable", "s_medium": "possible", "s_same": "même montant",
        "s_close": "montant proche ({pct} %)", "s_part": "paiement partiel ({paid} sur {total})",
        "s_fx": "autre devise", "s_ref": "même code {code}", "s_name": "nom dans le libellé bancaire",
        "s_label_amount": "{amount} {currency} dans le libellé bancaire",
        "s_other_co": "payé depuis le compte de {line_co}, au nom de {inv_co}",
        "s_generic_day": "même jour (le libellé ne nomme pas le fournisseur)",
        "s_generic_near": "à {days} j (le libellé ne nomme pas le fournisseur)",
        "s_rival": "un autre paiement correspond mieux à cette facture",
        "s_note_one": "1 rapprochement suggéré à vérifier dans l’onglet Rapprochements suggérés. Il ne compte comme "
                      "payé qu’une fois confirmé dans Papertight.",
        "s_note": "{n} rapprochements suggérés à vérifier dans l’onglet Rapprochements suggérés. Ils ne comptent comme "
                  "payés qu’une fois confirmés dans Papertight.",
        "see_suggested": "voir Rapprochements suggérés",
        "trace_note": "Fait par l’IA de Papertight avec le code ci-dessous, à partir de vos documents tels que lus le "
                      "{day}. Vérifiez les totaux avant de vous en servir.",
        "c_rows": "Lignes lues = lignes écrites", "c_paid": "Payé + sans paiement = TTC ({c})",
        "c_bank": "Rapproché + non rapproché = débits ({c})", "c_sum": "Lignes où HT + TVA diffère du TTC",
        "revenue": "Chiffre d’affaires", "costs": "Dépenses", "result_row": "Résultat", "month": "Mois",
        "side": "Côté", "net_used": "Montant retenu", "basis": "Base", "basis_net": "HT",
        "basis_calc": "TTC - TVA", "basis_gross": "TTC (TVA non lue)", "basis_paid": "TTC (taxes comprises)",
        "basis_mismatch": "TTC (HT + TVA ne tombent pas juste)", "no_name": "(nom non lu)",
        "pass": "OK", "fail": "ÉCART",
        "dup_detail": "Même fournisseur, montant et {what} que la ligne {row}", "dup_number": "numéro",
        "dup_day": "date",
        "footer": "", "footer_url": "",
        "recon_title": "Rapprochement mensuel", "sales": "Ventes", "client": "Client",
        "bank_lines": "Mouvements bancaires", "direction": "Sens", "credit": "Crédit", "debit": "Débit",
        "collected": "Encaissé au {to}", "owed": "Reste à encaisser", "credits": "Crédits bancaires",
        "bank_fees": "Frais bancaires", "missing_invoice": "Facture manquante",
        "opening_bal": "Solde d’ouverture", "closing_bal": "Solde de clôture relevé",
        "expected_closing": "Solde de clôture calculé", "other_dates_bal": "Autres dates du relevé",
        "net_movement": "Variation nette", "variance": "Écart",
        "tieout": "Contrôle du relevé bancaire", "money_in": "Encaissements (ventes)",
        "money_out": "Décaissements (dépenses)", "bal_missing": "Soldes non imprimés",
        "stat_matched": "Rapproché", "stat_matched_fx": "Rapproché (devise)", "stat_partial": "Partiel",
        "stat_suggested": "Suggéré", "stat_open": "Ouvert", "stat_paid": "Payé", "stat_collected": "Encaissé",
        "stat_bank_fee": "Frais bancaires", "stat_missing": "Pièce manquante",
        "x_bank_fee": "Frais bancaires (sans facture attendue)",
        "x_net_gt_gross": "HT supérieur au TTC (vérifier remise)", "x_stmt_issue": "Relevé bancaire à vérifier",
        "c_sales_rows": "Lignes ventes lues = écrites", "c_exp_rows": "Lignes dépenses lues = écrites",
        "c_collected": "Encaissé + reste à encaisser = TTC ventes ({c})",
        "c_credits": "Rapproché + non rapproché = crédits ({c})",
        "c_tieout": "Ouverture + crédits - débits = clôture ({c})",
        "c_net_gt_gross": "Lignes où le HT dépasse le TTC",
    },
}


def words(lang: str) -> dict:
    base = WORDS["fr" if lang == "fr" else "en"]
    footer = os.environ.get("XLSX_FOOTER_TEXT", "").strip()
    footer_url = os.environ.get("XLSX_FOOTER_URL", "").strip()
    if footer or footer_url:
        return {**base, "footer": footer, "footer_url": footer_url}
    return base


# The workbook.

def _day(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date() if value.tzinfo else value.date()
    return value


class Book:
    """XlsxWriter with every automatic conversion off, and the few kinds of cell this code writes."""

    def __init__(self, path: Path, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.wb = xlsxwriter.Workbook(str(path), {
            "strings_to_formulas": False, "strings_to_urls": False, "strings_to_numbers": False,
            "nan_inf_to_errors": True, "default_date_format": "yyyy-mm-dd"})
        add = self.wb.add_format
        self.f = {
            "title": add({"bold": True, "font_size": 16}),
            "section": add({"bold": True, "font_size": 12}),
            "note": add({"italic": True, "font_color": "#555555"}),
            "footer": add({"italic": True, "font_color": "#555555", "underline": 1}),
            "head": add({"bold": True, "bg_color": "#EEF3DD", "bottom": 1, "text_wrap": True, "valign": "top"}),
            "money": add({"num_format": "#,##0.00"}),
            "money_b": add({"num_format": "#,##0.00", "bold": True, "top": 1}),
            "int": add({"num_format": "0"}),
            "date": add({"num_format": "yyyy-mm-dd"}),
            "bold": add({"bold": True}),
            "bold_top": add({"bold": True, "top": 1}),
            "link": add({"font_color": "#1F5FBF", "underline": 1}),
            "pass": add({"bold": True, "font_color": "#2E7D32", "bg_color": "#E8F5E9"}),
            "warn": add({"bold": True, "font_color": "#8D5A00", "bg_color": "#FFF8E1"}),
            "fail": add({"bold": True, "font_color": "#B71C1C", "bg_color": "#FFEBEE"}),
        }

    def sheet(self, name: str):
        return self.wb.add_worksheet(name)

    def text(self, ws, row: int, col: int, value, fmt=None) -> None:
        if value is None or value == "":
            ws.write_blank(row, col, None, fmt)
        else:
            ws.write_string(row, col, str(value), fmt)

    def money(self, ws, row: int, col: int, value, fmt=None) -> None:
        if value is None:
            ws.write_blank(row, col, None)
        else:
            ws.write_number(row, col, float(value), fmt or self.f["money"])

    def date(self, ws, row: int, col: int, value) -> None:
        day = _day(value)
        if day is None:
            ws.write_blank(row, col, None)
        else:
            ws.write_datetime(row, col, datetime(day.year, day.month, day.day), self.f["date"])

    def doc_link(self, ws, row: int, col: int, document_id: int | None, filename: str | None) -> None:
        """A link to the document's page in Papertight (the reader signs in to open it)."""
        if document_id is None:
            ws.write_blank(row, col, None)
            return
        name = (filename or f"#{document_id}")[:250]
        try:
            ws.write_url(row, col, f"{self.base_url}/documents/{int(document_id)}", self.f["link"], string=name)
        except ValueError:  # no public address known (a test, a tool run): the name alone
            ws.write_string(row, col, name)

    def formula(self, ws, row: int, col: int, formula: str, value, fmt=None) -> None:
        ws.write_formula(row, col, formula, fmt, value if isinstance(value, str) else float(value))

    def setup_print(self, ws, *, header_row: int | None = None) -> None:
        ws.set_landscape()
        ws.fit_to_pages(1, 0)
        if header_row is not None:
            ws.repeat_rows(header_row)

    def header(self, ws, row: int, names: list[str], widths: list[int]) -> None:
        for col, (name, width) in enumerate(zip(names, widths, strict=True)):
            ws.write_string(row, col, name, self.f["head"])
            ws.set_column(col, col, width)
        ws.freeze_panes(row + 1, 0)
        self.setup_print(ws, header_row=row)

    def footer(self, ws, row: int, w: dict) -> None:
        """An optional discreet credit link at the bottom of a summary sheet."""
        text = (w.get("footer") or "").strip()
        url = (w.get("footer_url") or "").strip()
        if text and url:
            ws.write_url(row, 0, url, self.f["footer"], string=text)
        elif text:
            ws.write_string(row, 0, text, self.f["footer"])

    def close(self) -> None:
        self.wb.close()


def _range(sheet: str, col: int, first: int, last: int) -> str:
    """An absolute column range on a sheet, rows counted from 0 as XlsxWriter does."""
    name = xl_col_to_name(col)
    return f"{quote_sheetname(sheet)}!${name}${first + 1}:${name}${max(last, first) + 1}"


def _q(text: str) -> str:
    """A string inside an Excel formula. Only currency codes ([A-Z]{3}) go through here."""
    return '"' + text.replace('"', '""') + '"'


# What both reports read.

@dataclass
class Built:
    filename: str
    sources: list[int]
    summary: dict
    text: str                       # what the model reads back
    rows: int = 0


@dataclass
class Exceptions:
    rows: list[tuple] = field(default_factory=list)  # (what, day, who, amount, currency, detail, document id, filename)

    def add(self, what, day=None, who=None, amount=None, currency=None, detail=None, document_id=None, filename=None):
        self.rows.append((what, day, who, amount, currency, detail, document_id, filename))


def _reading(conn: Connection) -> int:
    return conn.execute("select count(*) as n from documents where status = any(%s)", [list(READING)]).fetchone()["n"]


def _numbering(rows: list[dict], more: list[int] = ()) -> list[int]:
    """The documents in the order the zip numbers them: each one once, as the rows first meet it."""
    seen: dict[int, None] = {}
    for doc in [r["document_id"] for r in rows] + list(more):
        seen.setdefault(doc, None)
    return list(seen)


def _signed(r: dict, name: str):
    """A credit note takes money back: its amounts count negative, whatever sign was read."""
    value = r[name]
    if value is None:
        return None
    return -abs(value) if r["type"] == "credit_note" else value


def _duplicates(rows: list[dict], w: dict, out: Exceptions, first_row: int) -> None:
    """Same counterparty, currency and gross, and the same number or the same day: likely the same bill twice."""
    by_number, by_day = {}, {}
    for i, r in enumerate(rows):
        if r["amount_gross"] is None or not r["currency"]:
            continue
        who = r["counterparty_id"] or r["counterparty"]
        base = (r["direction"], r["type"], who, r["currency"], abs(r["amount_gross"]))
        number = (r["number"] or "").strip().lower()
        for key, seen, what in (((*base, number), by_number, w["dup_number"]) if number else (None, None, None),
                                ((*base, _day(r["occurred_at"])), by_day, w["dup_day"])):
            if key is None:
                continue
            if key in seen:
                out.add(w["x_dup"], r["occurred_at"], r["counterparty"], _signed(r, "amount_gross"), r["currency"],
                        w["dup_detail"].format(what=what, row=seen[key] + first_row + 1), r["document_id"],
                        r["filename"])
                break
            seen[key] = i


def _write_exceptions(book: Book, w: dict, out: Exceptions) -> None:
    ws = book.sheet(w["exceptions"])
    book.header(ws, 0, [w["kind"], w["date"], w["counterparty"], w["amount"], w["currency"], w["detail"],
                        w["document"]], [34, 12, 30, 14, 9, 52, 36])
    for i, (what, day, who, amount, currency, detail, doc, filename) in enumerate(out.rows, start=1):
        book.text(ws, i, 0, what)
        book.date(ws, i, 1, day)
        book.text(ws, i, 2, who)
        book.money(ws, i, 3, amount)
        book.text(ws, i, 4, currency)
        book.text(ws, i, 5, detail)
        book.doc_link(ws, i, 6, doc, filename)
    if out.rows:
        ws.autofilter(0, 0, len(out.rows), 6)


def _write_sources(book: Book, w: dict, conn: Connection, sources: list[int]) -> None:
    names = {r["id"]: r for r in conn.execute("select id, filename, status from documents where id = any(%s)",
                                              [sources])}
    ws = book.sheet(w["sources"])
    book.header(ws, 0, [w["file_no"], w["document"], w["status"]], [9, 60, 14])
    for i, doc in enumerate(sources, start=1):
        ws.write_number(i, 0, i, book.f["int"])
        book.doc_link(ws, i, 1, doc, names.get(doc, {}).get("filename"))
        book.text(ws, i, 2, names.get(doc, {}).get("status"))


def _title(book: Book, ws, w: dict, title: str, date_from: date, date_to: date) -> int:
    """Title, period and when it was made; returns the next free row."""
    ws.write_string(0, 0, title, book.f["title"])
    ws.write_string(1, 0, f"{w['period']}{w['colon']}{date_from.isoformat()} {w['to']} {date_to.isoformat()}")
    ws.write_string(2, 0, f"{w['made']}{w['colon']}{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}", book.f["note"])
    book.setup_print(ws)
    return 4


_INVOICE_ROWS = """
    select r.id, r.document_id, r.type, r.direction, r.occurred_at, r.fields->>'number' as number,
           r.counterparty as counterparty_id, coalesce(e.name, r.fields->'parties'->>0) as counterparty,
           r.amount_net, r.amount_tax, r.amount_gross, r.currency, d.filename, d.status, o.name as company
    from records r join documents d on d.id = r.document_id left join entities e on e.id = r.counterparty
         left join entities o on o.id = r.own_entity
    where r.type in ('invoice', 'receipt', 'credit_note') and {where}
    order by r.occurred_at, r.id"""
_IN_PERIOD = "(r.occurred_at at time zone 'UTC')::date between %(from)s and %(to)s"
_OWN = "(%(own)s::bigint is null or r.own_entity = %(own)s)"


@dataclass
class Picked:
    """The invoice-like records a report reads, and those it can't count, each to show as an exception."""
    rows: list[dict]           # counted: the directions asked, in the period, of the company asked
    undated: list[dict]        # no date read: in no period
    undirected: list[dict]     # in the period, but not known whether sent or received
    no_company: list[dict]     # a company was asked, and none was read for these


def _invoices(conn: Connection, directions: list[str], date_from: date, date_to: date, own: dict | None) -> Picked:
    args = {"directions": directions, "from": date_from, "to": date_to, "own": own and own["id"]}
    pick = lambda where: conn.execute(_INVOICE_ROWS.format(where=where), args).fetchall()  # noqa: E731
    rows = pick(f"r.direction = any(%(directions)s) and {_IN_PERIOD} and {_OWN}")
    if len(rows) > MAX_ROWS:
        raise ExportError(f"{len(rows):,} documents fall in these dates, more than one file holds ({MAX_ROWS:,}). "
                          "Ask for a shorter period.")
    return Picked(
        rows=rows,
        undated=pick(f"r.direction = any(%(directions)s) and r.occurred_at is null and {_OWN}"),
        # With no side read there is rarely a company either: they may be the company's, so they are shown.
        undirected=pick(f"r.direction is null and {_IN_PERIOD} and ({_OWN} or r.own_entity is null)"),
        no_company=pick(f"r.direction = any(%(directions)s) and {_IN_PERIOD} and r.own_entity is null") if own else [],
    )


def _nothing_to_list(conn: Connection, directions: list[str], date_from: date, date_to: date, own: dict | None,
                     what: str, more: str = "") -> ExportError:
    """No file for an empty list (a user opened one and found nothing, 2026-12-02): the model gets the counts instead,
    and nothing is charged (the build fails, so its place goes back)."""
    everyone = conn.execute(
        f"""select count(*) as n from records r where r.type in ('invoice', 'receipt', 'credit_note')
            and r.direction = any(%(directions)s) and {_IN_PERIOD}""",
        {"directions": directions, "from": date_from, "to": date_to}).fetchone()["n"]
    scope = f" for {own['name']}" if own else ""
    text = f"No file made: there is no {what} dated {date_from.isoformat()} to {date_to.isoformat()}{scope}."
    if own and everyone:
        text += (f" There are {everyone} for all the user's companies together: say so and ask whether they want the "
                 "file without the company.")
    return ExportError(text + more + " Nothing was charged.")


def _left_out(picked: Picked, w: dict, out: Exceptions) -> dict[str, dict]:
    """The rows in the dates no total holds, as exceptions. Returns {currency: {"rows": n, "gross": sum}} of those
    with no side read, for what the model says."""
    missing: dict[str, dict] = {}
    for r in picked.undirected:
        out.add(w["x_nodir"], r["occurred_at"], r["counterparty"], _signed(r, "amount_gross"), r["currency"],
                w[r["type"]], r["document_id"], r["filename"])
        if r["currency"] and r["amount_gross"] is not None:
            m = missing.setdefault(r["currency"], {"rows": 0, "gross": Decimal(0)})
            m["rows"] += 1
            m["gross"] += _signed(r, "amount_gross")
    for r in picked.no_company:
        out.add(w["x_nocompany"], r["occurred_at"], r["counterparty"], _signed(r, "amount_gross"), r["currency"],
                w[r["type"]], r["document_id"], r["filename"])
    return missing


def _left_out_text(missing: dict[str, dict], picked: Picked) -> list[str]:
    lines = []
    if missing:
        lines.append("Not counted, because it is not known whether they were sent or received (listed under "
                     "Exceptions; the fix is to add the company they are addressed to in Who I am, or correct them): "
                     + "; ".join(f"{cur} {v['rows']} rows, {_fmt(v['gross'])}" for cur, v in sorted(missing.items())))
    if picked.no_company:
        lines.append(f"{len(picked.no_company)} rows have no company read and were not counted (under Exceptions).")
    if picked.undated:
        lines.append(f"{len(picked.undated)} rows have no date and are in no period (under Exceptions).")
    return lines


def _company(conn: Connection, company) -> dict | None:
    """One of the user's own entities (is_me), from its name, an alias or its id. None when none was asked."""
    if company is None or str(company).strip() == "":
        return None
    mine = conn.execute("select id, name, aliases from entities where is_me order by id").fetchall()
    text = str(company).strip()
    from classeur.identity import norm_name  # identity is light, but keep this module's imports minimal

    want = norm_name(text)
    exact = [m for m in mine if str(m["id"]) == text
             or want and want in {norm_name(n) for n in [m["name"], *(m["aliases"] or [])]}]
    close = exact or [m for m in mine if want and any(want in norm_name(n) or norm_name(n) in want
                                                      for n in [m["name"], *(m["aliases"] or [])] if norm_name(n))]
    if len(close) == 1:
        return {"id": close[0]["id"], "name": close[0]["name"]}
    names = ", ".join(m["name"] for m in mine) or "none yet"
    raise ExportError(f"{text!r} is not one of the user's own companies (Who I am lists: {names}). Use one of those "
                      "names, or no company for everything. If the company is the user's, they add it in Who I am.")


def _amount_exceptions(rows: list[dict], undated: list[dict], w: dict, out: Exceptions) -> tuple[int, int]:
    """Rows with no amount or currency, rows whose net + tax differs from gross, rows where net > gross, and rows with
    no date. Returns (sum_differs, net_exceeds_gross)."""
    differ = 0
    net_gt = 0
    for r in rows:
        if r["amount_gross"] is None or not r["currency"]:
            out.add(w["x_amount"], r["occurred_at"], r["counterparty"], None, r["currency"], w[r["type"]],
                    r["document_id"], r["filename"])
        else:
            if (r["amount_net"] is not None and r["amount_gross"] > 0
                    and r["amount_net"] - r["amount_gross"] > Decimal("0.02")):
                net_gt += 1
                out.add(w["x_net_gt_gross"], r["occurred_at"], r["counterparty"], _signed(r, "amount_gross"),
                        r["currency"], f"{r['amount_net']} > {r['amount_gross']}", r["document_id"], r["filename"])
            if r["amount_net"] is not None and r["amount_tax"] is not None \
                    and abs(r["amount_net"] + r["amount_tax"] - r["amount_gross"]) > Decimal("0.01"):
                differ += 1
                out.add(w["x_sum"], r["occurred_at"], r["counterparty"], _signed(r, "amount_gross"), r["currency"],
                        f"{r['amount_net']} + {r['amount_tax']} <> {r['amount_gross']}", r["document_id"], r["filename"])
    for r in undated:
        out.add(w["x_nodate"], None, r["counterparty"], _signed(r, "amount_gross"), r["currency"], w[r["type"]],
                r["document_id"], r["filename"])
    return differ, net_gt


def _fmt(value: Decimal) -> str:
    return f"{value:,.2f}"


def _fmt_for(value: Decimal, w: dict) -> str:
    """An amount written in the workbook's language: 1,240.00 in English, 1 240,00 in French."""
    text = _fmt(value)
    return text.replace(",", "\u00a0").replace(".", ",") if w is WORDS["fr"] else text


# Suggested matches: a debit no invoice explains, beside the open invoices it may pay. Only what the exact matcher
# (payments.match_payments) can't settle: a part payment (an Airbnb stay in instalments), a total with fees on top, a
# card paid in another currency, a booking code in the label. Never counted as paid: the user confirms them in the app.
SUGGEST_DAYS_BEFORE = 120  # an invoice this long before the debit can still be what it pays (stays booked ahead)
SUGGEST_DAYS_AFTER = 7     # a debit can come a little before its receipt (paid at booking, receipt later)
CLOSE_SHARE = Decimal("0.10")  # within 10% of the open amount: fees, tips, rounding
PART_SHARE = Decimal("0.10")   # a part payment pays at least a tenth: a 0.95 transfer fee is not one of an 18.00 bill
_CODE = re.compile(r"[A-Z0-9]{6,}")
# A scanned Bulgarian statement reads "HM RA8N5TYM" with Cyrillic letters that look Latin: read them back as Latin.
_LOOKALIKE = str.maketrans("АВЕКМНОРСТУХЗШаеорсух", "ABEKMHOPCTYXZWaeopcyx")
_LABEL_AMOUNT = re.compile(r"(?<!\d)(\d{1,3}(?:[ .,]\d{3})*[.,]\d{2}|\d+[.,]\d{2})\s*([A-Z]{3})\b")


def _label_amounts(label: str) -> set[tuple[Decimal, str]]:
    """Amounts a card label quotes in their own currency ("ПОС плащане 25.00 USD"): what a foreign payment was."""
    found = set()
    for number, currency in _LABEL_AMOUNT.findall((label or "").translate(_LOOKALIKE)):
        digits = re.sub(r"[ .,]", "", number)
        if len(digits) >= 3:
            found.add((Decimal(digits[:-2] + "." + digits[-2:]), currency))
    return found


def _codes(text: str) -> set[str]:
    """Booking codes, references and invoice numbers: six or more letters and digits, with at least one of each."""
    return {t for t in _CODE.findall(text.upper()) if re.search(r"[A-Z]", t) and re.search(r"\d", t)}


def _suggestions(conn: Connection, debits: list[dict], allocated: dict, own: dict | None, date_from: date,
                 date_to: date, w: dict, *, direction: str = "received",
                 include_other_company: bool = True, dismissed: set[str] | None = None) -> list[dict]:
    from classeur.payments import _alnum, _learned_aliases, _score, dismissed_suggestion_keys, suggestion_key

    mine = {r["id"]: r["name"] for r in conn.execute("select id, name from entities where is_me")}
    unexplained = [r for r in debits if abs(r["amount_gross"]) - allocated.get(r["id"], Decimal(0)) > CENT
                   and not is_bank_fee(r["label"], r["amount_gross"])]
    if not unexplained:
        return []
    invoices = conn.execute(
        """select r.id, r.document_id, r.occurred_at, r.currency, r.amount_gross, r.own_entity, r.counterparty,
                  r.direction, r.fields, r.fields->>'number' as number,
                  coalesce(e.name, r.fields->'parties'->>0) as name,
                  e.aliases, e.identifiers, p.remaining_amount, d.filename
           from records r join invoice_payments p on p.invoice_id = r.id join documents d on d.id = r.document_id
                left join entities e on e.id = r.counterparty
           where r.type in ('invoice', 'receipt') and r.direction = %(direction)s and p.remaining_amount > 0
             and (r.occurred_at at time zone 'UTC')::date between %(start)s and %(end)s
             and (%(own)s::bigint is null or r.own_entity = %(own)s or r.own_entity is null)""",
        {"direction": direction, "start": date_from - timedelta(days=SUGGEST_DAYS_BEFORE),
         "end": date_to + timedelta(days=SUGGEST_DAYS_AFTER), "own": own and own["id"]}).fetchall()
    if not invoices:
        return []
    learned = _learned_aliases(conn)
    dismissed_set = dismissed if dismissed is not None else dismissed_suggestion_keys(conn)
    # The codes printed on each candidate document (a booking code is often on the page, not in what was extracted).
    printed = {r["document_id"]: r["text"] for r in conn.execute(
        """select document_id, left(string_agg(text, ' ' order by id), 20000) as text from elements
           where document_id = any(%s) and kind <> 'row' group by document_id""",
        [list({i["document_id"] for i in invoices})])}
    codes = {i["id"]: _codes(f"{i['number'] or ''} {printed.get(i['document_id'], '')}") for i in invoices}
    found = []
    for d in unexplained:
        label, day = (d["label"] or "").translate(_LOOKALIKE), _day(d["occurred_at"])
        squashed, quoted = _alnum(label), _label_amounts(label)
        paid = abs(d["amount_gross"]) - allocated.get(d["id"], Decimal(0))
        b_key = d.get("bank_key") or str(d["id"])
        picks = []
        generic_exact = []
        for inv in invoices:
            gap = (day - _day(inv["occurred_at"])).days if day else 0
            if not -SUGGEST_DAYS_AFTER <= gap <= SUGGEST_DAYS_BEFORE:
                continue
            pair_key = suggestion_key(inv["document_id"], d["document_id"], b_key)
            if pair_key in dismissed_set:
                continue
            # The exact matcher keeps each company's books apart; a suggestion says when one paid for the other (a
            # stay in the owner's name on the company card), which is worth a look either way.
            other_co = bool(inv["own_entity"] and d.get("own_entity") and inv["own_entity"] != d["own_entity"])
            if other_co and not include_other_company:
                continue
            code = next((c for c in sorted(codes[inv["id"]], key=len, reverse=True) if c in squashed), None)
            inv_obj = {"name": inv["name"], "aliases": inv["aliases"], "fields": inv["fields"],
                       "identifiers": inv.get("identifiers"), "counterparty": inv.get("counterparty")}
            named = _score(inv_obj, label, learned=learned.get(inv.get("counterparty")),
                           line_counterparty=d.get("counterparty")) >= 1
            open_amount = inv["remaining_amount"]
            if not (code or named):
                # Layer 4: generic bank labels (e.g. "DEPOSIT" or "VIREMENT SEPA") that carry no merchant name.
                # Only surface when exact amount + same currency + tight date (-2..+3d) has a single unambiguous bill.
                if (not other_co and inv["currency"] == d["currency"] and abs(paid - open_amount) <= CENT
                        and -2 <= gap <= 3):
                    why_day = w["s_generic_day"] if gap == 0 else w["s_generic_near"].format(days=abs(gap))
                    generic_exact.append({
                        "debit": d, "invoice": inv, "fits": w["sep"].join([w["s_same"], why_day]),
                        "open": open_amount, "whole": True, "gap": abs(gap), "confidence": w["s_medium"],
                        "key": pair_key,
                    })
                continue
            if inv["currency"] != d["currency"] and (open_amount, inv["currency"]) in quoted:
                fit, rank = w["s_label_amount"].format(amount=_fmt_for(open_amount, w), currency=inv["currency"]), 4
            elif inv["currency"] != d["currency"]:
                fit, rank = w["s_fx"], 1
            elif abs(paid - open_amount) <= CENT:
                fit, rank = w["s_same"], 4
            elif abs(paid - open_amount) <= open_amount * CLOSE_SHARE:
                fit, rank = w["s_close"].format(pct=int(round(paid / open_amount * 100))), 3
            elif paid < open_amount and (code or paid >= open_amount * PART_SHARE):
                fit, rank = w["s_part"].format(paid=_fmt_for(paid, w), total=_fmt_for(open_amount, w)), 2
            else:
                continue  # more than the invoice, or a sliver of it (a fee): something else
            why = [w["s_ref"].format(code=code)] if code else []
            why += [w["s_name"]] if named else []
            if other_co:
                why.append(w["s_other_co"].format(line_co=mine.get(d["own_entity"], "?"),
                                                  inv_co=mine.get(inv["own_entity"], "?")))
            strong = bool(code) or (named and rank >= 3)
            picks.append(((bool(code), rank, named, -abs(gap)), {
                "debit": d, "invoice": inv, "fits": w["sep"].join([fit, *why]), "open": open_amount,
                "whole": rank >= 3, "key": pair_key,
                "gap": abs(gap), "confidence": w["s_high"] if strong else w["s_medium"]}))
        picks.sort(key=lambda p: p[0], reverse=True)
        if picks:
            # A likely one stands alone; otherwise the two best, so a guess never hides the other candidate.
            strong = picks[:1] if picks[0][1]["confidence"] == w["s_high"] else picks[:2]
            found += [p[1] for p in strong]
        elif len(generic_exact) == 1:
            found.append(generic_exact[0])
    # One invoice paid in full once: when several payments would pay all of it, only the nearest in time stays likely
    # (three monthly Vast.ai charges, one Vast.ai bill uploaded). Part payments may share an invoice: instalments.
    by_invoice: dict[int, list[dict]] = defaultdict(list)
    for s in found:
        if s["whole"]:
            by_invoice[s["invoice"]["id"]].append(s)
    for rivals in by_invoice.values():
        for s in sorted(rivals, key=lambda s: s["gap"])[1:]:
            s["confidence"] = w["s_medium"]
            s["fits"] += w["sep"] + w["s_rival"]
    return found


# The expense reconciliation.

def _scoped(title: str, own: dict | None) -> str:
    return f"{title}, {own['name']}" if own else title


def _file_name(title: str, date_from: date, date_to: date, w: dict) -> str:
    name = f"{title} {date_from.isoformat()} {w['to']} {date_to.isoformat()}.xlsx"
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", name).replace(", ", " ")


def build_expenses(conn: Connection, book: Book, w: dict, date_from: date, date_to: date,
                   own: dict | None = None, amounts: str = "gross") -> Built:  # it shows net, tax and gross side by side
    out = Exceptions()
    picked = _invoices(conn, ["received"], date_from, date_to, own)
    rows, undated = picked.rows, picked.undated
    ids = [r["id"] for r in rows]

    # Paid by the end date: dated evidence that still applies, in the invoice's currency.
    paid = defaultdict(Decimal)
    for e in conn.execute(
            """select invoice_id, invoice_amount from payment_evidence
               where applies and invoice_id = any(%(ids)s)
                 and (occurred_at is null or (occurred_at at time zone 'UTC')::date <= %(to)s)""",
            {"ids": ids, "to": date_to}):
        paid[e["invoice_id"]] += e["invoice_amount"]
    for e in conn.execute("""select invoice_id, label, occurred_at, bank_amount, bank_currency, document_id
                             from payment_evidence where not applies and invoice_id = any(%s)""", [ids]):
        out.add(w["x_stale"], e["occurred_at"], e["label"], e["bank_amount"], e["bank_currency"], None,
                e["document_id"])

    # Money out in the period, a line two statements share counted once (the lowest id stands for its copies).
    lines = conn.execute(
        """select r.id, r.document_id, r.occurred_at, r.fields->>'label' as label, r.amount_gross, r.currency,
                  r.own_entity, r.counterparty, d.filename,
                  coalesce(payment_reference(r.fields, r.amount_gross, r.currency), r.stable_key, r.id::text) as bank_key
           from records r join documents d on d.id = r.document_id
           where r.type = 'bank_line' and r.amount_gross < 0 and """ + _IN_PERIOD +
        # A line of no known company may be the company's: payments match it the same way (payment_evidence_rows).
        " and (" + _OWN + " or r.own_entity is null) order by r.occurred_at, r.id",
        {"from": date_from, "to": date_to, "own": own and own["id"]}).fetchall()
    if len(lines) > MAX_ROWS:
        raise ExportError(f"{len(lines):,} bank lines fall in these dates, more than one file holds. "
                          "Ask for a shorter period.")
    line_ids = [r["id"] for r in lines]
    in_period = set(line_ids)
    stands_for: dict[int, int] = {}
    for o in conn.execute("select id, other_id from overlapping_bank_lines where id = any(%s) order by id, other_id",
                          [line_ids]):
        if o["other_id"] in in_period:  # a copy outside the dates never stands for one inside them
            stands_for[o["id"]] = min(stands_for.get(o["id"], o["id"]), o["other_id"])
    # Follow a chain (c -> b -> a) to the first line.
    for k in list(stands_for):
        seen, v = {k}, stands_for[k]
        while v in stands_for and stands_for[v] != v and v not in seen:
            seen.add(v)
            v = stands_for[v]
        stands_for[k] = v
    debits = []
    for r in lines:
        rep = stands_for.get(r["id"], r["id"])
        if rep != r["id"]:
            out.add(w["x_copy"], r["occurred_at"], r["label"], r["amount_gross"], r["currency"], None,
                    r["document_id"], r["filename"])
        else:
            debits.append(r)
    allocated = defaultdict(Decimal)
    evidence = conn.execute(
        """select invoice_id, bank_line_id, document_id, confirmation_id, label, occurred_at, bank_amount,
                  bank_currency, bank_allocated, invoice_amount, invoice_currency
           from payment_evidence where applies and (invoice_id = any(%s) or bank_line_id = any(%s))
           order by occurred_at, bank_line_id, invoice_id""", [ids, line_ids]).fetchall()
    for e in evidence:
        if e["bank_line_id"] is not None:
            allocated[stands_for.get(e["bank_line_id"], e["bank_line_id"])] += e["bank_allocated"]

    if not rows:
        unexplained = sum((abs(r["amount_gross"]) for r in debits), Decimal(0))
        more = (f" The bank statements show {len(debits)} payments out in those dates ({_fmt(unexplained)} in all) "
                "with no invoice: tell the user, they may be missing receipts." if debits else "")
        raise _nothing_to_list(conn, ["received"], date_from, date_to, own, "invoice or receipt received", more)
    has_bank = bool(debits)
    sm = book.sheet(w["summary"])  # first, so it opens first; filled once the other sheets are written
    title = _scoped(w["expenses_title"] if has_bank else w["register_title"], own)
    reading = _reading(conn)
    sources = _numbering(rows, [r["document_id"] for r in debits])
    number_of = {doc: i for i, doc in enumerate(sources, start=1)}

    # Expenses.
    ws_exp = w["expenses"]
    ex = book.sheet(ws_exp)
    cols = [w["date"], w["type"], w["number"], w["supplier"], w["currency"], w["net"], w["tax"], w["gross"],
            w["paid"].format(to=date_to.isoformat()), w["open"], w["file_no"], w["document"], w["company"]]
    book.header(ex, 0, cols, [12, 12, 16, 32, 9, 14, 12, 14, 16, 16, 8, 40, 20])
    for i, r in enumerate(rows, start=1):
        book.date(ex, i, 0, r["occurred_at"])
        book.text(ex, i, 1, w[r["type"]])
        book.text(ex, i, 2, r["number"])
        book.text(ex, i, 3, r["counterparty"])
        book.text(ex, i, 4, r["currency"])
        book.money(ex, i, 5, _signed(r, "amount_net"))
        book.money(ex, i, 6, _signed(r, "amount_tax"))
        book.money(ex, i, 7, _signed(r, "amount_gross"))
        if r["type"] != "credit_note" and r["amount_gross"] is not None:
            got = paid.get(r["id"], Decimal(0))
            book.money(ex, i, 8, got)
            book.money(ex, i, 9, r["amount_gross"] - got)
            if has_bank and got == 0:
                out.add(w["x_open"], r["occurred_at"], r["counterparty"], r["amount_gross"], r["currency"],
                        r["number"], r["document_id"], r["filename"])
            elif has_bank and got + CENT < r["amount_gross"]:
                out.add(w["x_partial"], r["occurred_at"], r["counterparty"], r["amount_gross"] - got, r["currency"],
                        r["number"], r["document_id"], r["filename"])
            elif got > r["amount_gross"] + CENT:
                out.add(w["x_over"], r["occurred_at"], r["counterparty"], got - r["amount_gross"], r["currency"],
                        r["number"], r["document_id"], r["filename"])
        ex.write_number(i, 10, number_of[r["document_id"]], book.f["int"])
        book.doc_link(ex, i, 11, r["document_id"], r["filename"])
        book.text(ex, i, 12, r["company"])
    last_exp = max(len(rows), 1)
    if rows:
        ex.autofilter(0, 0, len(rows), len(cols) - 1)

    # Bank debits.
    ws_bank = w["bank"]
    bk = book.sheet(ws_bank)
    book.header(bk, 0, [w["date"], w["label"], w["currency"], w["amount"], w["allocated"], w["remaining"],
                        w["file_no"], w["document"]], [12, 44, 9, 14, 16, 16, 8, 40])
    for i, r in enumerate(debits, start=1):
        amount = abs(r["amount_gross"])
        got = allocated.get(r["id"], Decimal(0))
        book.date(bk, i, 0, r["occurred_at"])
        book.text(bk, i, 1, r["label"])
        book.text(bk, i, 2, r["currency"])
        book.money(bk, i, 3, amount)
        book.money(bk, i, 4, got)
        book.money(bk, i, 5, amount - got)
        bk.write_number(i, 6, number_of[r["document_id"]], book.f["int"])
        book.doc_link(bk, i, 7, r["document_id"], r["filename"])
        if amount - got > CENT:
            kind_key = "x_bank_fee" if is_bank_fee(r["label"], amount) else "x_bank"
            out.add(w[kind_key], r["occurred_at"], r["label"], amount - got, r["currency"], None, r["document_id"],
                    r["filename"])
    last_bank = max(len(debits), 1)
    if debits:
        bk.autofilter(0, 0, len(debits), 7)

    # Allocations: which bank line paid which invoice, for the invoices of the period and the debits of the period.
    inv_ids = sorted({e["invoice_id"] for e in evidence})
    invoices = {r["id"]: r for r in conn.execute(
        """select r.id, r.occurred_at, r.fields->>'number' as number, coalesce(e.name, r.fields->'parties'->>0) as who,
                  r.amount_gross, r.currency
           from records r left join entities e on e.id = r.counterparty where r.id = any(%s)""", [inv_ids])}
    al = book.sheet(w["allocations"])
    book.header(al, 0, [w["invoice_date"], w["supplier"], w["number"], w["invoice_amount"], w["currency"],
                        w["bank_date"], w["label"], w["bank_amount"], w["currency"], w["allocated_bank"],
                        w["allocated_invoice"], w["confirmed"]], [12, 30, 16, 14, 9, 12, 40, 14, 9, 16, 16, 12])
    for i, e in enumerate(evidence, start=1):
        inv = invoices.get(e["invoice_id"], {})
        book.date(al, i, 0, inv.get("occurred_at"))
        book.text(al, i, 1, inv.get("who"))
        book.text(al, i, 2, inv.get("number"))
        book.money(al, i, 3, inv.get("amount_gross"))
        book.text(al, i, 4, inv.get("currency"))
        book.date(al, i, 5, e["occurred_at"])
        book.text(al, i, 6, e["label"])
        book.money(al, i, 7, e["bank_amount"])
        book.text(al, i, 8, e["bank_currency"])
        book.money(al, i, 9, e["bank_allocated"])
        book.money(al, i, 10, e["invoice_amount"])
        book.text(al, i, 11, w["yes"] if e["confirmation_id"] is not None else w["no"])

    # Suggested matches: what the exact matcher left, with what fits and why. Not counted as paid.
    suggested = _suggestions(conn, debits, allocated, own, date_from, date_to, w)
    sg = book.sheet(w["suggested"])
    book.header(sg, 0, [w["bank_date"], w["label"], w["bank_amount"], w["currency"], w["invoice_date"], w["supplier"],
                        w["number"], w["invoice_amount"], w["open_amount"], w["currency"], w["fits"], w["likely"],
                        w["document"]], [12, 40, 14, 9, 12, 28, 16, 14, 14, 9, 66, 11, 36])
    for i, s in enumerate(suggested, start=1):
        d, inv = s["debit"], s["invoice"]
        book.date(sg, i, 0, d["occurred_at"])
        book.text(sg, i, 1, d["label"])
        book.money(sg, i, 2, abs(d["amount_gross"]))
        book.text(sg, i, 3, d["currency"])
        book.date(sg, i, 4, inv["occurred_at"])
        book.text(sg, i, 5, inv["name"])
        book.text(sg, i, 6, inv["number"])
        book.money(sg, i, 7, inv["amount_gross"])
        book.money(sg, i, 8, s["open"])
        book.text(sg, i, 9, inv["currency"])
        book.text(sg, i, 10, s["fits"])
        book.text(sg, i, 11, s["confidence"])
        book.doc_link(sg, i, 12, inv["document_id"], inv["filename"])
    if suggested:
        sg.autofilter(0, 0, len(suggested), 12)
    with_suggestion = {s["debit"]["id"] for s in suggested}
    for k, row in enumerate(out.rows):  # point the debits with a suggestion to it
        if row[0] == w["x_bank"]:
            match = next((d for d in debits if d["document_id"] == row[6] and d["label"] == row[2]
                          and _day(d["occurred_at"]) == _day(row[1]) and d["id"] in with_suggestion), None)
            if match is not None:
                out.rows[k] = (*row[:5], w["see_suggested"], *row[6:])

    differ, _ = _amount_exceptions(rows, undated, w, out)
    missing = _left_out(picked, w, out)
    _duplicates(rows, w, out, first_row=1)
    if reading:
        out.add(w["x_reading"], detail=w["still_reading"].format(n=reading))

    # Summary: per currency, each figure a formula over the sheets above, saved with its value.
    currencies = sorted({r["currency"] for r in rows if r["currency"] and CURRENCY.fullmatch(r["currency"])}
                        | {r["currency"] for r in debits if r["currency"] and CURRENCY.fullmatch(r["currency"])})
    at = _title(book, sm, w, title, date_from, date_to)
    if not has_bank:
        sm.write_string(at, 0, w["no_bank"], book.f["note"])
        at += 1
    if reading:
        sm.write_string(at, 0, w["still_reading"].format(n=reading), book.f["note"])
        at += 1
    if suggested:
        sm.write_string(at, 0, w["s_note_one"] if len(suggested) == 1 else w["s_note"].format(n=len(suggested)), book.f["note"])
        at += 1
    at += 1
    heads = [w["currency"], w["count"], w["net"], w["tax"], w["gross"], w["credit_notes"], w["total"],
             w["paid"].format(to=date_to.isoformat()), w["open"], w["debits"], w["matched"], w["unmatched"]]
    for col, name in enumerate(heads):
        sm.write_string(at, col, name, book.f["head"])
    sm.set_column(0, 0, 10)
    sm.set_column(1, len(heads) - 1, 16)
    E = lambda col: _range(ws_exp, col, 1, last_exp)  # noqa: E731
    B = lambda col: _range(ws_bank, col, 1, last_bank)  # noqa: E731
    inv_w, cn_w = _q(w["invoice"]), _q(w["credit_note"])
    rec_w = _q(w["receipt"])
    totals = {}
    for k, cur in enumerate(currencies, start=at + 1):
        mine = [r for r in rows if r["currency"] == cur]
        bills = [r for r in mine if r["type"] != "credit_note" and r["amount_gross"] is not None]
        credits = [r for r in mine if r["type"] == "credit_note" and r["amount_gross"] is not None]
        v = {
            "count": len([r for r in mine if r["type"] != "credit_note"]),
            "net": sum((_signed(r, "amount_net") or 0 for r in mine), Decimal(0)),
            "tax": sum((_signed(r, "amount_tax") or 0 for r in mine), Decimal(0)),
            "gross": sum((r["amount_gross"] for r in bills), Decimal(0)),
            "credits": sum((_signed(r, "amount_gross") for r in credits), Decimal(0)),
            "paid": sum((paid.get(r["id"], Decimal(0)) for r in bills), Decimal(0)),
            "debits": sum((abs(r["amount_gross"]) for r in debits if r["currency"] == cur), Decimal(0)),
            "matched": sum((allocated.get(r["id"], Decimal(0)) for r in debits if r["currency"] == cur), Decimal(0)),
        }
        v["open"] = v["gross"] - v["paid"]
        v["total"] = v["gross"] + v["credits"]
        v["unmatched"] = v["debits"] - v["matched"]
        totals[cur] = v
        c = _q(cur)
        row = k
        sm.write_string(row, 0, cur, book.f["bold"])
        book.formula(sm, row, 1, f"=COUNTIFS({E(4)},{c},{E(1)},{inv_w})+COUNTIFS({E(4)},{c},{E(1)},{rec_w})",
                     v["count"], book.f["int"])
        book.formula(sm, row, 2, f"=SUMIFS({E(5)},{E(4)},{c})", v["net"], book.f["money"])
        book.formula(sm, row, 3, f"=SUMIFS({E(6)},{E(4)},{c})", v["tax"], book.f["money"])
        book.formula(sm, row, 4, f"=SUMIFS({E(7)},{E(4)},{c},{E(1)},\"<>\"&{cn_w})", v["gross"], book.f["money"])
        book.formula(sm, row, 5, f"=SUMIFS({E(7)},{E(4)},{c},{E(1)},{cn_w})", v["credits"], book.f["money"])
        book.formula(sm, row, 6, f"={xl_rowcol_to_cell(row, 4)}+{xl_rowcol_to_cell(row, 5)}", v["total"],
                     book.f["money"])
        book.formula(sm, row, 7, f"=SUMIFS({E(8)},{E(4)},{c})", v["paid"], book.f["money"])
        book.formula(sm, row, 8, f"=SUMIFS({E(9)},{E(4)},{c})", v["open"], book.f["money"])
        book.formula(sm, row, 9, f"=SUMIFS({B(3)},{B(2)},{c})", v["debits"], book.f["money"])
        book.formula(sm, row, 10, f"=SUMIFS({B(4)},{B(2)},{c})", v["matched"], book.f["money"])
        book.formula(sm, row, 11, f"=SUMIFS({B(5)},{B(2)},{c})", v["unmatched"], book.f["money"])
    book.footer(sm, at + len(currencies) + 2, w)

    # Checks: each a formula over the sheets, saved with its result.
    ck = book.sheet(w["checks"])
    book.header(ck, 0, [w["check"], w["expected"], w["found"], w["result"]], [52, 16, 16, 10])
    # The type column: every row has one (the currency column misses rows whose currency wasn't read).
    checks = [(w["c_rows"], len(rows), f"=COUNTA({_range(ws_exp, 1, 1, last_exp)})", Decimal(len(rows)))]
    for cur, v in totals.items():
        c = _q(cur)
        checks.append((w["c_paid"].format(c=cur), v["gross"],
                       f"=SUMIFS({E(8)},{E(4)},{c})+SUMIFS({E(9)},{E(4)},{c})", v["paid"] + v["open"]))
        if has_bank:
            checks.append((w["c_bank"].format(c=cur), v["debits"],
                           f"=SUMIFS({B(4)},{B(2)},{c})+SUMIFS({B(5)},{B(2)},{c})", v["matched"] + v["unmatched"]))
    checks.append((w["c_sum"], 0, None, Decimal(differ)))
    for i, (name, expected, formula, found) in enumerate(checks, start=1):
        ck.write_string(i, 0, name)
        book.money(ck, i, 1, expected)
        if formula:
            book.formula(ck, i, 2, formula, found, book.f["money"])
        else:
            book.money(ck, i, 2, found)
        ok = abs(Decimal(expected) - found) < CENT
        e, f = xl_rowcol_to_cell(i, 1), xl_rowcol_to_cell(i, 2)
        book.formula(ck, i, 3, f'=IF(ABS({e}-{f})<0.005,{_q(w["pass"])},{_q(w["fail"])})',
                     w["pass"] if ok else w["fail"], book.f["pass"] if ok else book.f["fail"])

    _write_exceptions(book, w, out)
    _write_sources(book, w, conn, sources)

    lines_text = []
    for cur, v in totals.items():
        part = (f"{cur}: {v['count']} invoices and receipts, gross {_fmt(v['gross'])}, credit notes "
                f"{_fmt(v['credits'])}, paid by {date_to.isoformat()} {_fmt(v['paid'])}, no payment found "
                f"{_fmt(v['open'])}")
        if has_bank:
            part += f"; bank debits {_fmt(v['debits'])}, of which {_fmt(v['unmatched'])} not matched to an invoice"
        lines_text.append(part)
    text = "\n".join([
        f"{title}, {date_from.isoformat()} to {date_to.isoformat()}: {len(rows)} expense rows, {len(debits)} bank "
        f"debits, {len(out.rows)} exceptions.",
        *lines_text,
        *([] if has_bank else ["No bank statement covers these dates, so payments could not be checked: say so."]),
        *([f"{len(suggested)} suggested matches (not confirmed, not counted as paid; the user confirms them on the "
           "invoice's page): " + "; ".join(
               f"{s['debit']['label'][:40]} {_fmt(abs(s['debit']['amount_gross']))} {s['debit']['currency']} -> "
               f"{s['invoice']['name']} {_fmt(s['open'])} {s['invoice']['currency']} ({s['fits']})"
               for s in suggested[:6])] if suggested else []),
        *_left_out_text(missing, picked),
        *([f"{reading} documents are still being read and may add rows."] if reading else []),
    ])
    return Built(filename=_file_name(title, date_from, date_to, w),
                 sources=sources, rows=len(rows),
                 summary={"rows": len(rows), "bank_lines": len(debits), "exceptions": len(out.rows),
                          "suggested": len(suggested),
                          "currencies": currencies, "title": title},
                 text=text)


# The P&L from invoices.

def _months(date_from: date, date_to: date) -> list[str]:
    first, last = date_from.year * 12 + date_from.month - 1, date_to.year * 12 + date_to.month - 1
    return [f"{m // 12:04d}-{m % 12 + 1:02d}" for m in range(first, last + 1)]


def _net_used(r: dict, amounts: str = "net") -> tuple[Decimal | None, str]:
    """The amount the P&L adds up for a row, and why. Net of tax, unless taxes included was asked, or the document's
    net and tax don't add up to its total: then what was paid is the one number that is surely right (a Trip.com
    receipt read "fare" as net and left seat fees out of both, 2026-12-02)."""
    if amounts == "gross" and r["amount_gross"] is not None:
        return _signed(r, "amount_gross"), "basis_paid"
    if None not in (r["amount_net"], r["amount_tax"], r["amount_gross"]) \
            and abs((r["amount_net"] + r["amount_tax"]) - r["amount_gross"]) > Decimal("0.01"):
        return _signed(r, "amount_gross"), "basis_mismatch"
    if r["amount_net"] is not None:
        return _signed(r, "amount_net"), "basis_net"
    if r["amount_gross"] is not None and r["amount_tax"] is not None:
        value = r["amount_gross"] - r["amount_tax"]
        return (-abs(value) if r["type"] == "credit_note" else value), "basis_calc"
    return _signed(r, "amount_gross"), "basis_gross"


def build_pnl(conn: Connection, book: Book, w: dict, date_from: date, date_to: date, own: dict | None = None,
              amounts: str = "net") -> Built:
    months = _months(date_from, date_to)
    if len(months) > MAX_MONTHS:
        raise ExportError(f"A P&L holds at most {MAX_MONTHS} months. Ask for a shorter period.")
    out = Exceptions()
    picked = _invoices(conn, ["sent", "received"], date_from, date_to, own)
    rows, undated = picked.rows, picked.undated
    if not rows:
        raise _nothing_to_list(conn, ["sent", "received"], date_from, date_to, own, "invoice, receipt or credit note")
    title = _scoped(w["pnl_title"], own)
    reading = _reading(conn)
    sources = _numbering(rows)
    number_of = {doc: i for i, doc in enumerate(sources, start=1)}
    pl = book.sheet(w["pnl"])  # first, so it opens first; filled once the lines are written
    differ, _ = _amount_exceptions(rows, undated, w, out)
    missing = _left_out(picked, w, out)
    _duplicates(rows, w, out, first_row=1)

    # Lines: every row the P&L adds up, with the amount used.
    ws_lines = w["lines"]
    ln = book.sheet(ws_lines)
    book.header(ln, 0, [w["date"], w["month"], w["side"], w["type"], w["number"], w["counterparty"], w["currency"],
                        w["net"], w["tax"], w["gross"], w["net_used"], w["basis"], w["file_no"], w["document"],
                        w["company"]],
                [12, 9, 12, 12, 16, 32, 9, 14, 12, 14, 14, 18, 8, 40, 20])
    # (currency, side, counterparty) -> month -> amount
    grid: dict[tuple[str, str, str], dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for i, r in enumerate(rows, start=1):
        used, basis = _net_used(r, amounts)
        side = "revenue" if r["direction"] == "sent" else "costs"
        month = _day(r["occurred_at"]).strftime("%Y-%m")
        book.date(ln, i, 0, r["occurred_at"])
        book.text(ln, i, 1, month)
        book.text(ln, i, 2, w[side])
        book.text(ln, i, 3, w[r["type"]])
        book.text(ln, i, 4, r["number"])
        book.text(ln, i, 5, r["counterparty"] or w["no_name"])
        book.text(ln, i, 6, r["currency"])
        book.money(ln, i, 7, _signed(r, "amount_net"))
        book.money(ln, i, 8, _signed(r, "amount_tax"))
        book.money(ln, i, 9, _signed(r, "amount_gross"))
        book.money(ln, i, 10, used)
        book.text(ln, i, 11, w[basis])
        ln.write_number(i, 12, number_of[r["document_id"]], book.f["int"])
        book.doc_link(ln, i, 13, r["document_id"], r["filename"])
        book.text(ln, i, 14, r["company"])
        if used is None or not r["currency"] or not CURRENCY.fullmatch(r["currency"]):
            continue
        if basis == "basis_gross":
            out.add(w["x_gross"], r["occurred_at"], r["counterparty"], used, r["currency"], w[r["type"]],
                    r["document_id"], r["filename"])
        grid[(r["currency"], side, r["counterparty"] or w["no_name"])][month] += used
    if rows:
        ln.autofilter(0, 0, len(rows), 14)
    if reading:
        out.add(w["x_reading"], detail=w["still_reading"].format(n=reading))

    # The P&L: one block per currency, revenue then expenses, a row per counterparty, a column per month.
    at = _title(book, pl, w, title, date_from, date_to)
    pl.write_string(at, 0, w["pnl_note_gross" if amounts == "gross" else "pnl_note"], book.f["note"])
    at += 1
    if reading:
        pl.write_string(at, 0, w["still_reading"].format(n=reading), book.f["note"])
        at += 1
    pl.set_column(0, 0, 36)
    pl.set_column(1, len(months) + 1, 13)
    currencies = sorted({cur for cur, _, _ in grid})
    total_col = len(months) + 1
    results = {}
    for cur in currencies:
        at += 1
        pl.write_string(at, 0, cur, book.f["head"])
        for j, m in enumerate(months, start=1):
            pl.write_string(at, j, m, book.f["head"])
        pl.write_string(at, total_col, w["total_col"], book.f["head"])
        at += 1
        section_rows = {}
        for side in ("revenue", "costs"):
            names = sorted((who for c, s, who in grid if c == cur and s == side),
                           key=lambda who: -sum(grid[(cur, side, who)].values()))
            head = at
            pl.write_string(head, 0, w[side], book.f["bold"])
            sums = defaultdict(Decimal)
            for k, who in enumerate(names, start=head + 1):
                pl.write_string(k, 0, who)
                cells = grid[(cur, side, who)]
                for j, m in enumerate(months, start=1):
                    if m in cells:
                        book.money(pl, k, j, cells[m])
                        sums[m] += cells[m]
                total = sum(cells.values(), Decimal(0))
                book.formula(pl, k, total_col,
                             f"=SUM({xl_rowcol_to_cell(k, 1)}:{xl_rowcol_to_cell(k, len(months))})", total,
                             book.f["money"])
            first, last = head + 1, head + len(names)
            for j, m in enumerate(months, start=1):
                formula = (f"=SUM({xl_rowcol_to_cell(first, j)}:{xl_rowcol_to_cell(last, j)})" if names else "=0")
                book.formula(pl, head, j, formula, sums[m], book.f["money_b"])
            grand = sum(sums.values(), Decimal(0))
            book.formula(pl, head, total_col,
                         f"=SUM({xl_rowcol_to_cell(head, 1)}:{xl_rowcol_to_cell(head, len(months))})", grand,
                         book.f["money_b"])
            section_rows[side] = (head, sums, grand)
            at = last + 2 if names else head + 2
        rev_row, rev, rev_total = section_rows["revenue"]
        cost_row, cost, cost_total = section_rows["costs"]
        pl.write_string(at, 0, w["result_row"], book.f["bold_top"])
        for j, m in enumerate(months + ["total"], start=1):
            value = (rev_total - cost_total) if m == "total" else rev[m] - cost[m]
            book.formula(pl, at, j, f"={xl_rowcol_to_cell(rev_row, j)}-{xl_rowcol_to_cell(cost_row, j)}", value,
                         book.f["money_b"])
        results[cur] = (rev_total, cost_total, rev_total - cost_total)
        at += 2
    book.footer(pl, at if currencies else at + 1, w)

    _write_exceptions(book, w, out)
    _write_sources(book, w, conn, sources)
    text = "\n".join([
        f"P&L from invoices{', ' + own['name'] + ' only' if own else ''}, {date_from.isoformat()} to "
        f"{date_to.isoformat()}: {len(rows)} invoices, receipts and credit notes counted, {len(out.rows)} exceptions, "
        + ("taxes included (what was paid)." if amounts == "gross" else
           "net of tax where the tax was read. If some taxes can't be reclaimed (foreign VAT, travel taxes and fees), "
           "say so and offer the same P&L with amounts 'gross'."),
        *[f"{cur}: revenue {_fmt(r)}, expenses {_fmt(c)}, result {_fmt(x)}" for cur, (r, c, x) in results.items()],
        "It only holds what is invoiced: salaries, bank fees and costs with no invoice are not in it. Say so.",
        *([f"{differ} rows have net + tax different from gross."] if differ else []),
        *_left_out_text(missing, picked),
        *([f"{reading} documents are still being read and may add rows."] if reading else []),
    ])
    return Built(filename=_file_name(title, date_from, date_to, w),
                 sources=sources, rows=len(rows),
                 summary={"rows": len(rows), "exceptions": len(out.rows), "currencies": currencies,
                          "title": title},
                 text=text)


def _criterion(text: str) -> str:
    """A SUMIFS criterion that matches this exact text: = forces equality, ~ keeps * ? ~ literal, "" escapes quotes."""
    return "=" + re.sub(r"([*?~])", r"~\1", text).replace('"', '""')


def build_statements(conn: Connection, book: Book, w: dict, date_from: date, date_to: date, own: dict | None = None,
                     amounts: str = "net") -> Built:
    """The income statements in the user's workbooks side by side: a Portfolio that adds the properties up, and
    every number in Data with the cell it came from."""
    from classeur import statements
    from classeur.store import file_path  # store imports this module

    found = statements.find_all(conn, file_path)
    read = [f for f in found if f.statement]
    if not read:
        raise ExportError("No uploaded workbook holds an income statement with a column per month (Excel files "
                          "with P&L lines such as revenue, GOP or net income under month headers). Tell the user.")
    first, last = date(date_from.year, date_from.month, 1), date(date_to.year, date_to.month, 1)
    months_seen = sorted({c.month for f in read for c in f.statement.columns if c.month})

    # Data: one row per number kept. Monthly columns in the dates; a statement's own totals only when all its
    # months are in them (a Total or a T12 adds up months the user may not have asked for).
    data = []  # (property, currency, line, ratio, column label, month, version, value, doc, filename, cell)
    used_docs = []
    for f in read:
        st = f.statement
        monthly = [c for c in st.columns if c.month]
        whole = all(first <= c.month <= last for c in monthly)
        kept = [c for c in st.columns if (c.month and first <= c.month <= last) or (not c.month and whole)]
        if not kept:
            continue
        used_docs.append(f.document_id)
        name = st.property or f.filename.rsplit(".", 1)[0]
        for line in st.lines:
            for c in kept:
                if c.col in line.values:
                    data.append((name, st.currency or "", line.label, line.ratio, c.label, c.month, c.version,
                                 line.values[c.col], f.document_id, f.filename, st.cell(line.row, c.col)))
    if not data:
        span = f"{months_seen[0]:%b %Y} to {months_seen[-1]:%b %Y}" if months_seen else "no month"
        raise ExportError(f"The workbooks' statements cover {span}, nothing in {date_from} to {date_to}. Ask "
                          "again with dates in that range (or tell the user which months exist).")
    title = w["st_title"]
    out = Exceptions()
    pf = book.sheet(w["st_portfolio"])

    ws = book.sheet(w["st_data"])
    book.header(ws, 0, [w["st_property"], w["currency"], w["st_line"], w["st_column"], w["month"], w["st_version"],
                        w["amount"], w["st_workbook"], w["st_cell"]], [30, 10, 40, 16, 10, 16, 16, 40, 18])
    for i, (prop, cur, line, _ratio, col, month, version, value, doc, filename, cell) in enumerate(data, start=1):
        book.text(ws, i, 0, prop)
        book.text(ws, i, 1, cur)
        book.text(ws, i, 2, line)
        book.text(ws, i, 3, col)
        book.text(ws, i, 4, month.strftime("%Y-%m") if month else "")
        book.text(ws, i, 5, version)
        book.money(ws, i, 6, value)
        book.doc_link(ws, i, 7, doc, filename)
        book.text(ws, i, 8, cell)
    ws.autofilter(0, 0, len(data), 8)
    n = len(data) + 1
    rng = {k: f"'{w['st_data']}'!${c}$2:${c}${n}" for k, c in (("cur", "B"), ("line", "C"), ("col", "D"),
                                                                     ("version", "F"), ("amount", "G"))}

    # Portfolio: per currency, a row per line (in the workbooks' order), a column per column label and version.
    # Keys fold case to match Excel's case-insensitive SUMIFS so cached totals equal recalculated Excel formulas.
    props = sorted({d[0] for d in data})
    order_lines: list[str] = []
    seen_lines: dict[str, str] = {}
    order_cols: list[tuple[date, str, str]] = []
    seen_cols: dict[tuple[date, str, str], tuple[date, str, str]] = {}
    sums, ratio_lines, line_props = defaultdict(Decimal), set(), defaultdict(set)
    for prop, cur, line, ratio, col, month, version, value, *_ in data:
        lkey = line.casefold()
        canon_line = seen_lines.get(lkey)
        if canon_line is None:
            canon_line = line
            seen_lines[lkey] = canon_line
            order_lines.append(canon_line)
        ckey_fold = (month or date.max, col.casefold(), version.casefold())
        canon_col = seen_cols.get(ckey_fold)
        if canon_col is None:
            canon_col = (month or date.max, col, version)
            seen_cols[ckey_fold] = canon_col
            order_cols.append(canon_col)
        if ratio:
            ratio_lines.add(canon_line)
        else:
            sums[(cur.casefold(), canon_line, canon_col[1], canon_col[2])] += value
        line_props[canon_line].add(prop)
    month_cols = sorted(k for k in order_cols if k[0] != date.max)
    other_cols = [k for k in order_cols if k[0] == date.max]
    cols = month_cols + other_cols
    at = _title(book, pf, w, title, date_from, date_to)
    pf.write_string(at, 0, w["st_note"], book.f["note"])
    at += 1
    pf.set_column(0, 0, 44)
    pf.set_column(1, len(cols), 14)
    currencies = sorted({d[1] for d in data})
    totals = {}
    for cur in currencies:
        at += 1
        pf.write_string(at, 0, cur or w["currency"], book.f["head"])
        for j, (_, col, version) in enumerate(cols, start=1):
            pf.write_string(at, j, f"{col}\n{version}".strip(), book.f["head"])
        pf.set_row(at, 30)
        at += 1
        for line in order_lines:
            pf.write_string(at, 0, line)
            if line in ratio_lines:
                pf.write_string(at, 1, w["st_rate"], book.f["note"])
                at += 1
                continue
            for j, (_, col, version) in enumerate(cols, start=1):
                value = sums.get((cur.casefold(), line, col, version))
                if value is None:
                    continue
                book.formula(pf, at, j, f"=SUMIFS({rng['amount']},{rng['cur']},\"{_criterion(cur)}\","
                                        f"{rng['line']},\"{_criterion(line)}\",{rng['col']},\"{_criterion(col)}\","
                                        f"{rng['version']},\"{_criterion(version)}\")", value)
                totals[(cur, line, col, version)] = value
            at += 1
    book.footer(pf, at + 1, w)
    pf.freeze_panes(0, 1)

    # Properties: what was read where.
    pr = book.sheet(w["st_properties"])
    book.header(pr, 0, [w["st_property"], w["currency"], w["st_workbook"], w["st_sheet"], w["st_lines"],
                        w["st_months"], w["st_versions"]], [30, 10, 40, 16, 8, 20, 30])
    row = 1
    for f in read:
        if f.document_id not in used_docs:
            continue
        st = f.statement
        months = [c.month for c in st.columns if c.month and first <= c.month <= last]
        book.text(pr, row, 0, st.property or f.filename.rsplit(".", 1)[0])
        book.text(pr, row, 1, st.currency)
        book.doc_link(pr, row, 2, f.document_id, f.filename)
        book.text(pr, row, 3, st.sheet)
        pr.write_number(row, 4, len(st.lines), book.f["int"])
        book.text(pr, row, 5, f"{min(months):%b %Y} – {max(months):%b %Y}" if months else "")
        book.text(pr, row, 6, ", ".join(dict.fromkeys(c.version for c in st.columns if c.version)))
        row += 1

    for f in found:
        if not f.statement:
            out.add(w["st_no_statement"], detail=f.why, document_id=f.document_id, filename=f.filename)
    for line in order_lines:
        if len(line_props[line]) < len(props):
            out.add(w["st_partial"], who=line, detail=w["st_in"].format(n=len(line_props[line]), total=len(props)))
    odd = sorted({cur for cur in currencies if not CURRENCY.fullmatch(cur)})
    for cur in odd:
        out.add(w["st_currency"], detail=w["st_currency_detail"].format(cur=cur or "?"))
    _write_exceptions(book, w, out)

    key_lines = [line for line in order_lines if statements.KEY.search(line) and line not in ratio_lines]
    actual = [k for k in month_cols if k[2].lower().startswith(("actual", "réel", "act"))]
    text = [f"P&L across properties from {len(used_docs)} workbooks ({len(props)} properties), "
            f"{date_from} to {date_to}: {len(order_lines)} lines, {len(data)} numbers, each from its own cell."]
    for cur in currencies:
        for line in key_lines[:6]:
            total = sum((totals.get((cur, line, col, version), Decimal(0)) for _, col, version in actual), Decimal(0))
            text.append(f"{cur or 'no currency'} · {line}: {_fmt(total)} over the monthly '{actual[0][2] if actual else ''}' columns")
    skipped = [f for f in found if not f.statement]
    if skipped:
        text.append(f"{len(skipped)} workbooks hold no income statement (for example market or KPI reports): "
                    "left out, listed in Exceptions.")
    if odd:
        text.append(f"The workbooks state the currency as {', '.join(repr(c) for c in odd)}: tell the user to check "
                    "every property reports in the same currency before reading the totals.")
    text.append("Rates (ADR, occupancy, RevPAR, %) are not added up across properties.")
    return Built(filename=_file_name(title, date_from, date_to, w), sources=used_docs, rows=len(data),
                 summary={"rows": len(data), "properties": len(props), "exceptions": len(out.rows),
                          "currencies": currencies, "title": title},
                 text="\n".join(text))


def _to_dec(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).strip())
        return d if d.is_finite() else None
    except Exception:
        return None


def _statement_meta(conn: Connection, bank_doc_ids: list[int], bank_lines: list[dict],
                    date_from: date, date_to: date) -> tuple[dict[str, tuple[Decimal, Decimal, Decimal]], list[tuple[int, str, str]]]:
    """Reads opening/closing balances and any net movement from value-date lines on the same statement outside
    date_from..date_to (only when a single statement covers a currency), plus any unresolved extraction issues."""
    if not bank_doc_ids:
        return {}, []
    doc_currencies: dict[int, set[str]] = defaultdict(set)
    for r in bank_lines:
        if r.get("currency") and CURRENCY.fullmatch(r["currency"]):
            doc_currencies[r["document_id"]].add(r["currency"])
    rows = conn.execute(
        """select d.id, d.filename, d.extraction->'issues' as issues,
                  r.fields->>'opening_balance' as opening_balance, r.fields->>'closing_balance' as closing_balance
           from documents d left join records r on r.document_id = d.id and r.type <> 'bank_line'
           where d.id = any(%s) order by d.id""",
        [bank_doc_ids]).fetchall()
    other_net: dict[tuple[int, str], Decimal] = defaultdict(Decimal)
    for r in conn.execute(
            """select document_id, currency, coalesce(sum(amount_gross), 0) as other_net
               from records
               where type = 'bank_line' and document_id = any(%(ids)s) and amount_gross <> 0
                 and (occurred_at is null or not ((occurred_at at time zone 'UTC')::date between %(from)s and %(to)s))
               group by document_id, currency""",
            {"ids": bank_doc_ids, "from": date_from, "to": date_to}):
        if r["currency"]:
            other_net[(r["document_id"], r["currency"])] += r["other_net"]
    by_cur: dict[str, list[tuple[Decimal, Decimal, Decimal]]] = defaultdict(list)
    stmt_issues: list[tuple[int, str, str]] = []
    seen_docs: set[int] = set()
    for r in rows:
        if r["id"] in seen_docs:
            continue
        seen_docs.add(r["id"])
        issues = r["issues"]
        if isinstance(issues, list):
            for msg in issues:
                stmt_issues.append((r["id"], r["filename"], str(msg)))
        op, cl = _to_dec(r["opening_balance"]), _to_dec(r["closing_balance"])
        curs = doc_currencies.get(r["id"], set())
        if op is not None and cl is not None and len(curs) == 1:
            cur = next(iter(curs))
            by_cur[cur].append((op, cl, other_net.get((r["id"], cur), Decimal(0))))
    balances = {cur: items[0] for cur, items in by_cur.items() if len(items) == 1}
    return balances, stmt_issues


def build_reconciliation(conn: Connection, book: Book, w: dict, date_from: date, date_to: date,
                         own: dict | None = None, amounts: str = "gross") -> Built:
    """Full monthly reconciliation: Money In (sales), Money Out (expenses), every bank line (credits and debits)
    with explicit status, statement balance tie-out, suggested matches, live checks, exceptions, and sources."""
    out = Exceptions()
    picked_sales = _invoices(conn, ["sent"], date_from, date_to, own)
    picked_exp = _invoices(conn, ["received"], date_from, date_to, own)
    sales_rows, exp_rows = picked_sales.rows, picked_exp.rows
    all_rows = sales_rows + exp_rows
    ids = [r["id"] for r in all_rows]

    # Paid/collected by the end date in each invoice's currency.
    paid = defaultdict(Decimal)
    paid_fx: set[int] = set()
    if ids:
        for e in conn.execute(
                """select invoice_id, invoice_amount, bank_currency, invoice_currency from payment_evidence
                   where applies and invoice_id = any(%(ids)s)
                     and (occurred_at is null or (occurred_at at time zone 'UTC')::date <= %(to)s)""",
                {"ids": ids, "to": date_to}):
            paid[e["invoice_id"]] += e["invoice_amount"]
            if e["bank_currency"] and e["invoice_currency"] and e["bank_currency"] != e["invoice_currency"]:
                paid_fx.add(e["invoice_id"])
        for e in conn.execute("""select invoice_id, label, occurred_at, bank_amount, bank_currency, document_id
                                 from payment_evidence where not applies and invoice_id = any(%s)""", [ids]):
            out.add(w["x_stale"], e["occurred_at"], e["label"], e["bank_amount"], e["bank_currency"], None,
                    e["document_id"])

    # Every bank line in the period (credits and debits), deduplicated across overlapping statements.
    raw_lines = conn.execute(
        """select r.id, r.document_id, r.occurred_at, r.fields->>'label' as label, r.amount_gross, r.currency,
                  r.own_entity, r.counterparty, d.filename,
                  coalesce(payment_reference(r.fields, r.amount_gross, r.currency), r.stable_key, r.id::text) as bank_key
           from records r join documents d on d.id = r.document_id
           where r.type = 'bank_line' and r.amount_gross <> 0 and """ + _IN_PERIOD +
        " and (" + _OWN + " or r.own_entity is null) order by r.occurred_at, r.id",
        {"from": date_from, "to": date_to, "own": own and own["id"]}).fetchall()
    if len(raw_lines) > MAX_ROWS:
        raise ExportError(f"{len(raw_lines):,} bank lines fall in these dates, more than one file holds. "
                          "Ask for a shorter period.")
    line_ids = [r["id"] for r in raw_lines]
    in_period = set(line_ids)
    stands_for: dict[int, int] = {}
    if line_ids:
        for o in conn.execute("select id, other_id from overlapping_bank_lines where id = any(%s) order by id, other_id",
                              [line_ids]):
            if o["other_id"] in in_period:
                stands_for[o["id"]] = min(stands_for.get(o["id"], o["id"]), o["other_id"])
    for k in list(stands_for):
        seen, v = {k}, stands_for[k]
        while v in stands_for and stands_for[v] != v and v not in seen:
            seen.add(v)
            v = stands_for[v]
        stands_for[k] = v
    bank_lines = []
    for r in raw_lines:
        rep = stands_for.get(r["id"], r["id"])
        if rep != r["id"]:
            out.add(w["x_copy"], r["occurred_at"], r["label"], r["amount_gross"], r["currency"], None,
                    r["document_id"], r["filename"])
        else:
            bank_lines.append(r)

    if not all_rows and not bank_lines:
        raise _nothing_to_list(conn, ["sent", "received"], date_from, date_to, own, "invoice, receipt or bank line")

    allocated = defaultdict(Decimal)
    allocated_fx: set[int] = set()
    evidence = conn.execute(
        """select invoice_id, bank_line_id, document_id, confirmation_id, label, occurred_at, bank_amount,
                  bank_currency, bank_allocated, invoice_amount, invoice_currency
           from payment_evidence where applies and (invoice_id = any(%s) or bank_line_id = any(%s))
           order by occurred_at, bank_line_id, invoice_id""", [ids, line_ids]).fetchall() if (ids or line_ids) else []
    for e in evidence:
        if e["bank_line_id"] is not None:
            rep = stands_for.get(e["bank_line_id"], e["bank_line_id"])
            allocated[rep] += e["bank_allocated"]
            if e["bank_currency"] and e["invoice_currency"] and e["bank_currency"] != e["invoice_currency"]:
                allocated_fx.add(rep)

    debits = [r for r in bank_lines if r["amount_gross"] < 0]
    credits = [r for r in bank_lines if r["amount_gross"] > 0]
    has_bank = bool(bank_lines)
    suggested_out = _suggestions(conn, debits, allocated, own, date_from, date_to, w, direction="received")
    suggested_in = _suggestions(conn, credits, allocated, own, date_from, date_to, w, direction="sent")
    suggested = suggested_in + suggested_out
    suggested_bank_ids = {s["debit"]["id"] for s in suggested}
    suggested_inv_ids = {s["invoice"]["id"] for s in suggested}

    bank_doc_ids = sorted({r["document_id"] for r in bank_lines})
    balances, stmt_issues = _statement_meta(conn, bank_doc_ids, bank_lines, date_from, date_to)
    for doc_id, filename, msg in stmt_issues:
        out.add(w["x_stmt_issue"], detail=msg, document_id=doc_id, filename=filename)

    sm = book.sheet(w["summary"])  # opens first
    title = _scoped(w["recon_title"], own)
    reading = _reading(conn)
    sources = _numbering(all_rows, [r["document_id"] for r in bank_lines])
    number_of = {doc: i for i, doc in enumerate(sources, start=1)}

    def _write_inv_sheet(ws_name: str, rows: list[dict], party_col: str, settled_col: str, open_col: str,
                         settled_label: str) -> int:
        ws = book.sheet(ws_name)
        cols = [w["date"], w["type"], w["number"], party_col, w["currency"], w["net"], w["tax"], w["gross"],
                settled_col, open_col, w["status"], w["file_no"], w["document"], w["company"]]
        book.header(ws, 0, cols, [12, 12, 16, 32, 9, 14, 12, 14, 16, 16, 14, 8, 40, 20])
        for i, r in enumerate(rows, start=1):
            book.date(ws, i, 0, r["occurred_at"])
            book.text(ws, i, 1, w[r["type"]])
            book.text(ws, i, 2, r["number"])
            book.text(ws, i, 3, r["counterparty"])
            book.text(ws, i, 4, r["currency"])
            book.money(ws, i, 5, _signed(r, "amount_net"))
            book.money(ws, i, 6, _signed(r, "amount_tax"))
            book.money(ws, i, 7, _signed(r, "amount_gross"))
            if r["type"] != "credit_note" and r["amount_gross"] is not None:
                got = paid.get(r["id"], Decimal(0))
                rem = r["amount_gross"] - got
                book.money(ws, i, 8, got)
                book.money(ws, i, 9, rem)
                if got + CENT >= r["amount_gross"] and got <= r["amount_gross"] + CENT:
                    st_text = w["stat_matched_fx"] if r["id"] in paid_fx else settled_label
                    book.text(ws, i, 10, st_text, book.f["pass"])
                elif got > r["amount_gross"] + CENT:
                    book.text(ws, i, 10, w["x_over"], book.f["warn"])
                    out.add(w["x_over"], r["occurred_at"], r["counterparty"], got - r["amount_gross"], r["currency"],
                            r["number"], r["document_id"], r["filename"])
                elif got > 0:
                    book.text(ws, i, 10, w["stat_partial"], book.f["warn"])
                    if has_bank:
                        out.add(w["x_partial"], r["occurred_at"], r["counterparty"], rem, r["currency"],
                                r["number"], r["document_id"], r["filename"])
                elif r["id"] in suggested_inv_ids:
                    book.text(ws, i, 10, w["stat_suggested"], book.f["warn"])
                    if has_bank:
                        out.add(w["x_open"], r["occurred_at"], r["counterparty"], r["amount_gross"], r["currency"],
                                w["see_suggested"], r["document_id"], r["filename"])
                else:
                    book.text(ws, i, 10, w["stat_open"], book.f["fail"] if has_bank else book.f["note"])
                    if has_bank:
                        out.add(w["x_open"], r["occurred_at"], r["counterparty"], r["amount_gross"], r["currency"],
                                r["number"], r["document_id"], r["filename"])
            ws.write_number(i, 11, number_of[r["document_id"]], book.f["int"])
            book.doc_link(ws, i, 12, r["document_id"], r["filename"])
            book.text(ws, i, 13, r["company"])
        if rows:
            ws.autofilter(0, 0, len(rows), len(cols) - 1)
        return max(len(rows), 1)

    ws_sales, ws_exp, ws_bank = w["sales"], w["expenses"], w["bank_lines"]
    last_sales = _write_inv_sheet(ws_sales, sales_rows, w["client"], w["collected"].format(to=date_to.isoformat()),
                                  w["owed"], w["stat_collected"])
    last_exp = _write_inv_sheet(ws_exp, exp_rows, w["supplier"], w["paid"].format(to=date_to.isoformat()),
                                w["open"], w["stat_paid"])

    # Bank lines (both credits and debits, positive amounts with Direction column).
    bl = book.sheet(ws_bank)
    book.header(bl, 0, [w["date"], w["direction"], w["label"], w["currency"], w["amount"], w["allocated"],
                        w["remaining"], w["status"], w["file_no"], w["document"]],
                [12, 10, 48, 9, 14, 16, 16, 18, 8, 40])
    for i, r in enumerate(bank_lines, start=1):
        is_credit = r["amount_gross"] > 0
        amount = abs(r["amount_gross"])
        got = allocated.get(r["id"], Decimal(0))
        rem = amount - got
        book.date(bl, i, 0, r["occurred_at"])
        book.text(bl, i, 1, w["credit"] if is_credit else w["debit"])
        book.text(bl, i, 2, r["label"])
        book.text(bl, i, 3, r["currency"])
        book.money(bl, i, 4, amount)
        book.money(bl, i, 5, got)
        book.money(bl, i, 6, rem)
        if rem <= CENT:
            st_text = w["stat_matched_fx"] if r["id"] in allocated_fx else w["stat_matched"]
            book.text(bl, i, 7, st_text, book.f["pass"])
        elif got > 0:
            book.text(bl, i, 7, w["stat_partial"], book.f["warn"])
            out.add(w["x_bank"], r["occurred_at"], r["label"], rem, r["currency"],
                    w["see_suggested"] if r["id"] in suggested_bank_ids else None, r["document_id"], r["filename"])
        elif not is_credit and is_bank_fee(r["label"], amount):
            book.text(bl, i, 7, w["stat_bank_fee"], book.f["note"])
            out.add(w["x_bank_fee"], r["occurred_at"], r["label"], rem, r["currency"], None,
                    r["document_id"], r["filename"])
        elif r["id"] in suggested_bank_ids:
            book.text(bl, i, 7, w["stat_suggested"], book.f["warn"])
            out.add(w["x_bank"], r["occurred_at"], r["label"], rem, r["currency"], w["see_suggested"],
                    r["document_id"], r["filename"])
        else:
            book.text(bl, i, 7, w["stat_missing"], book.f["fail"])
            out.add(w["x_bank"], r["occurred_at"], r["label"], rem, r["currency"], None,
                    r["document_id"], r["filename"])
        bl.write_number(i, 8, number_of[r["document_id"]], book.f["int"])
        book.doc_link(bl, i, 9, r["document_id"], r["filename"])
    last_bank = max(len(bank_lines), 1)
    if bank_lines:
        bl.autofilter(0, 0, len(bank_lines), 9)

    # Allocations.
    inv_ids = sorted({e["invoice_id"] for e in evidence})
    invoices = {r["id"]: r for r in conn.execute(
        """select r.id, r.occurred_at, r.fields->>'number' as number, coalesce(e.name, r.fields->'parties'->>0) as who,
                  r.amount_gross, r.currency
           from records r left join entities e on e.id = r.counterparty where r.id = any(%s)""", [inv_ids])} if inv_ids else {}
    al = book.sheet(w["allocations"])
    book.header(al, 0, [w["invoice_date"], w["counterparty"], w["number"], w["invoice_amount"], w["currency"],
                        w["bank_date"], w["label"], w["bank_amount"], w["currency"], w["allocated_bank"],
                        w["allocated_invoice"], w["confirmed"]], [12, 30, 16, 14, 9, 12, 40, 14, 9, 16, 16, 12])
    for i, e in enumerate(evidence, start=1):
        inv = invoices.get(e["invoice_id"], {})
        book.date(al, i, 0, inv.get("occurred_at"))
        book.text(al, i, 1, inv.get("who"))
        book.text(al, i, 2, inv.get("number"))
        book.money(al, i, 3, inv.get("amount_gross"))
        book.text(al, i, 4, inv.get("currency"))
        book.date(al, i, 5, e["occurred_at"])
        book.text(al, i, 6, e["label"])
        book.money(al, i, 7, e["bank_amount"])
        book.text(al, i, 8, e["bank_currency"])
        book.money(al, i, 9, e["bank_allocated"])
        book.money(al, i, 10, e["invoice_amount"])
        book.text(al, i, 11, w["yes"] if e["confirmation_id"] is not None else w["no"])

    # Suggested matches.
    sg = book.sheet(w["suggested"])
    book.header(sg, 0, [w["bank_date"], w["label"], w["bank_amount"], w["currency"], w["invoice_date"],
                        w["counterparty"], w["number"], w["invoice_amount"], w["open_amount"], w["currency"],
                        w["fits"], w["likely"], w["document"]],
                [12, 40, 14, 9, 12, 28, 16, 14, 14, 9, 66, 11, 36])
    for i, s in enumerate(suggested, start=1):
        d, inv = s["debit"], s["invoice"]
        book.date(sg, i, 0, d["occurred_at"])
        book.text(sg, i, 1, d["label"])
        book.money(sg, i, 2, abs(d["amount_gross"]))
        book.text(sg, i, 3, d["currency"])
        book.date(sg, i, 4, inv["occurred_at"])
        book.text(sg, i, 5, inv["name"])
        book.text(sg, i, 6, inv["number"])
        book.money(sg, i, 7, inv["amount_gross"])
        book.money(sg, i, 8, s["open"])
        book.text(sg, i, 9, inv["currency"])
        book.text(sg, i, 10, s["fits"])
        book.text(sg, i, 11, s["confidence"])
        book.doc_link(sg, i, 12, inv["document_id"], inv["filename"])
    if suggested:
        sg.autofilter(0, 0, len(suggested), 12)

    differ_s, net_gt_s = _amount_exceptions(sales_rows, picked_sales.undated, w, out)
    differ_e, net_gt_e = _amount_exceptions(exp_rows, picked_exp.undated, w, out)
    differ, net_gt = differ_s + differ_e, net_gt_s + net_gt_e
    missing_s = _left_out(picked_sales, w, out)
    missing_e = _left_out(picked_exp, w, out)
    _duplicates(sales_rows, w, out, first_row=1)
    _duplicates(exp_rows, w, out, first_row=1)
    if reading:
        out.add(w["x_reading"], detail=w["still_reading"].format(n=reading))

    # Summary: Statement tie-out, Money in (sales), Money out (expenses), all live Excel formulas.
    currencies = sorted({r["currency"] for r in all_rows if r["currency"] and CURRENCY.fullmatch(r["currency"])}
                        | {r["currency"] for r in bank_lines if r["currency"] and CURRENCY.fullmatch(r["currency"])})
    bank_curs = sorted({r["currency"] for r in bank_lines if r["currency"] and CURRENCY.fullmatch(r["currency"])})
    sales_curs = sorted({r["currency"] for r in sales_rows if r["currency"] and CURRENCY.fullmatch(r["currency"])}
                        | {r["currency"] for r in credits if r["currency"] and CURRENCY.fullmatch(r["currency"])})
    exp_curs = sorted({r["currency"] for r in exp_rows if r["currency"] and CURRENCY.fullmatch(r["currency"])}
                      | {r["currency"] for r in debits if r["currency"] and CURRENCY.fullmatch(r["currency"])})

    S = lambda col: _range(ws_sales, col, 1, last_sales)  # noqa: E731
    E = lambda col: _range(ws_exp, col, 1, last_exp)  # noqa: E731
    B = lambda col: _range(ws_bank, col, 1, last_bank)  # noqa: E731
    inv_w, rec_w, cn_w = _q(w["invoice"]), _q(w["receipt"]), _q(w["credit_note"])
    cred_w, deb_w, fee_w = _q(w["credit"]), _q(w["debit"]), _q(w["stat_bank_fee"])

    at = _title(book, sm, w, title, date_from, date_to)
    if not has_bank:
        sm.write_string(at, 0, w["no_bank"], book.f["note"])
        at += 1
    if reading:
        sm.write_string(at, 0, w["still_reading"].format(n=reading), book.f["note"])
        at += 1
    if suggested:
        sm.write_string(at, 0, w["s_note_one"] if len(suggested) == 1 else w["s_note"].format(n=len(suggested)), book.f["note"])
        at += 1
    sm.set_column(0, 0, 12)
    sm.set_column(1, 12, 16)

    tieout_checks = []
    if bank_curs:
        at += 1
        sm.write_string(at, 0, w["tieout"], book.f["section"])
        at += 1
        tie_heads = [w["currency"], w["opening_bal"], w["credits"], w["debits"], w["other_dates_bal"],
                     w["net_movement"], w["expected_closing"], w["closing_bal"], w["variance"], w["result"]]
        for col, name in enumerate(tie_heads):
            sm.write_string(at, col, name, book.f["head"])
        at += 1
        for cur in bank_curs:
            c = _q(cur)
            cr_val = sum((abs(r["amount_gross"]) for r in credits if r["currency"] == cur), Decimal(0))
            db_val = sum((abs(r["amount_gross"]) for r in debits if r["currency"] == cur), Decimal(0))
            sm.write_string(at, 0, cur, book.f["bold"])
            book.formula(sm, at, 2, f"=SUMIFS({B(4)},{B(3)},{c},{B(1)},{cred_w})", cr_val, book.f["money"])
            book.formula(sm, at, 3, f"=SUMIFS({B(4)},{B(3)},{c},{B(1)},{deb_w})", db_val, book.f["money"])
            if cur in balances:
                op, cl, other_mv = balances[cur]
                net_mv = cr_val - db_val + other_mv
                exp_cl = op + net_mv
                var = exp_cl - cl
                ok = abs(var) <= Decimal("0.02")
                book.money(sm, at, 1, op)
                book.money(sm, at, 4, other_mv)
                book.formula(sm, at, 5,
                             f"={xl_rowcol_to_cell(at, 2)}-{xl_rowcol_to_cell(at, 3)}+{xl_rowcol_to_cell(at, 4)}",
                             net_mv, book.f["money"])
                book.formula(sm, at, 6, f"={xl_rowcol_to_cell(at, 1)}+{xl_rowcol_to_cell(at, 5)}", exp_cl, book.f["money"])
                book.money(sm, at, 7, cl)
                book.formula(sm, at, 8, f"={xl_rowcol_to_cell(at, 6)}-{xl_rowcol_to_cell(at, 7)}", var, book.f["money"])
                v_cell = xl_rowcol_to_cell(at, 8)
                book.formula(sm, at, 9, f'=IF(ABS({v_cell})<=0.02,{_q(w["pass"])},{_q(w["fail"])})',
                             w["pass"] if ok else w["fail"], book.f["pass"] if ok else book.f["fail"])
                tieout_checks.append((cur, cl, f"={xl_rowcol_to_cell(at, 6)}", exp_cl))
            else:
                net_mv = cr_val - db_val
                book.formula(sm, at, 5, f"={xl_rowcol_to_cell(at, 2)}-{xl_rowcol_to_cell(at, 3)}", net_mv, book.f["money"])
                sm.write_string(at, 9, w["bal_missing"], book.f["note"])
            at += 1

    sales_totals = {}
    if sales_curs:
        at += 1
        sm.write_string(at, 0, w["money_in"], book.f["section"])
        at += 1
        s_heads = [w["currency"], w["count"], w["net"], w["tax"], w["gross"], w["credit_notes"], w["total"],
                   w["collected"].format(to=date_to.isoformat()), w["owed"], w["credits"], w["matched"], w["unmatched"]]
        for col, name in enumerate(s_heads):
            sm.write_string(at, col, name, book.f["head"])
        at += 1
        for cur in sales_curs:
            mine = [r for r in sales_rows if r["currency"] == cur]
            bills = [r for r in mine if r["type"] != "credit_note" and r["amount_gross"] is not None]
            cns = [r for r in mine if r["type"] == "credit_note" and r["amount_gross"] is not None]
            v = {
                "count": len([r for r in mine if r["type"] != "credit_note"]),
                "net": sum((_signed(r, "amount_net") or 0 for r in mine), Decimal(0)),
                "tax": sum((_signed(r, "amount_tax") or 0 for r in mine), Decimal(0)),
                "gross": sum((r["amount_gross"] for r in bills), Decimal(0)),
                "credits_cn": sum((_signed(r, "amount_gross") for r in cns), Decimal(0)),
                "collected": sum((paid.get(r["id"], Decimal(0)) for r in bills), Decimal(0)),
                "bank_credits": sum((abs(r["amount_gross"]) for r in credits if r["currency"] == cur), Decimal(0)),
                "matched": sum((allocated.get(r["id"], Decimal(0)) for r in credits if r["currency"] == cur), Decimal(0)),
            }
            v["owed"] = v["gross"] - v["collected"]
            v["total"] = v["gross"] + v["credits_cn"]
            v["unmatched"] = v["bank_credits"] - v["matched"]
            sales_totals[cur] = v
            c = _q(cur)
            sm.write_string(at, 0, cur, book.f["bold"])
            book.formula(sm, at, 1, f"=COUNTIFS({S(4)},{c},{S(1)},{inv_w})+COUNTIFS({S(4)},{c},{S(1)},{rec_w})",
                         v["count"], book.f["int"])
            book.formula(sm, at, 2, f"=SUMIFS({S(5)},{S(4)},{c})", v["net"], book.f["money"])
            book.formula(sm, at, 3, f"=SUMIFS({S(6)},{S(4)},{c})", v["tax"], book.f["money"])
            book.formula(sm, at, 4, f"=SUMIFS({S(7)},{S(4)},{c},{S(1)},\"<>\"&{cn_w})", v["gross"], book.f["money"])
            book.formula(sm, at, 5, f"=SUMIFS({S(7)},{S(4)},{c},{S(1)},{cn_w})", v["credits_cn"], book.f["money"])
            book.formula(sm, at, 6, f"={xl_rowcol_to_cell(at, 4)}+{xl_rowcol_to_cell(at, 5)}", v["total"], book.f["money"])
            book.formula(sm, at, 7, f"=SUMIFS({S(8)},{S(4)},{c})", v["collected"], book.f["money"])
            book.formula(sm, at, 8, f"=SUMIFS({S(9)},{S(4)},{c})", v["owed"], book.f["money"])
            book.formula(sm, at, 9, f"=SUMIFS({B(4)},{B(3)},{c},{B(1)},{cred_w})", v["bank_credits"], book.f["money"])
            book.formula(sm, at, 10, f"=SUMIFS({B(5)},{B(3)},{c},{B(1)},{cred_w})", v["matched"], book.f["money"])
            book.formula(sm, at, 11, f"=SUMIFS({B(6)},{B(3)},{c},{B(1)},{cred_w})", v["unmatched"], book.f["money"])
            at += 1

    exp_totals = {}
    if exp_curs:
        at += 1
        sm.write_string(at, 0, w["money_out"], book.f["section"])
        at += 1
        e_heads = [w["currency"], w["count"], w["net"], w["tax"], w["gross"], w["credit_notes"], w["total"],
                   w["paid"].format(to=date_to.isoformat()), w["open"], w["debits"], w["matched"], w["bank_fees"],
                   w["missing_invoice"]]
        for col, name in enumerate(e_heads):
            sm.write_string(at, col, name, book.f["head"])
        at += 1
        for cur in exp_curs:
            mine = [r for r in exp_rows if r["currency"] == cur]
            bills = [r for r in mine if r["type"] != "credit_note" and r["amount_gross"] is not None]
            cns = [r for r in mine if r["type"] == "credit_note" and r["amount_gross"] is not None]
            cur_debits = [r for r in debits if r["currency"] == cur]
            fee_sum = sum((abs(r["amount_gross"]) - allocated.get(r["id"], Decimal(0)) for r in cur_debits
                           if abs(r["amount_gross"]) - allocated.get(r["id"], Decimal(0)) > CENT
                           and allocated.get(r["id"], Decimal(0)) == 0 and is_bank_fee(r["label"], abs(r["amount_gross"]))),
                          Decimal(0))
            v = {
                "count": len([r for r in mine if r["type"] != "credit_note"]),
                "net": sum((_signed(r, "amount_net") or 0 for r in mine), Decimal(0)),
                "tax": sum((_signed(r, "amount_tax") or 0 for r in mine), Decimal(0)),
                "gross": sum((r["amount_gross"] for r in bills), Decimal(0)),
                "credits_cn": sum((_signed(r, "amount_gross") for r in cns), Decimal(0)),
                "paid": sum((paid.get(r["id"], Decimal(0)) for r in bills), Decimal(0)),
                "debits": sum((abs(r["amount_gross"]) for r in cur_debits), Decimal(0)),
                "matched": sum((allocated.get(r["id"], Decimal(0)) for r in cur_debits), Decimal(0)),
                "fees": fee_sum,
            }
            v["open"] = v["gross"] - v["paid"]
            v["total"] = v["gross"] + v["credits_cn"]
            v["unmatched"] = v["debits"] - v["matched"]
            v["missing"] = v["unmatched"] - v["fees"]
            exp_totals[cur] = v
            c = _q(cur)
            sm.write_string(at, 0, cur, book.f["bold"])
            book.formula(sm, at, 1, f"=COUNTIFS({E(4)},{c},{E(1)},{inv_w})+COUNTIFS({E(4)},{c},{E(1)},{rec_w})",
                         v["count"], book.f["int"])
            book.formula(sm, at, 2, f"=SUMIFS({E(5)},{E(4)},{c})", v["net"], book.f["money"])
            book.formula(sm, at, 3, f"=SUMIFS({E(6)},{E(4)},{c})", v["tax"], book.f["money"])
            book.formula(sm, at, 4, f"=SUMIFS({E(7)},{E(4)},{c},{E(1)},\"<>\"&{cn_w})", v["gross"], book.f["money"])
            book.formula(sm, at, 5, f"=SUMIFS({E(7)},{E(4)},{c},{E(1)},{cn_w})", v["credits_cn"], book.f["money"])
            book.formula(sm, at, 6, f"={xl_rowcol_to_cell(at, 4)}+{xl_rowcol_to_cell(at, 5)}", v["total"], book.f["money"])
            book.formula(sm, at, 7, f"=SUMIFS({E(8)},{E(4)},{c})", v["paid"], book.f["money"])
            book.formula(sm, at, 8, f"=SUMIFS({E(9)},{E(4)},{c})", v["open"], book.f["money"])
            book.formula(sm, at, 9, f"=SUMIFS({B(4)},{B(3)},{c},{B(1)},{deb_w})", v["debits"], book.f["money"])
            book.formula(sm, at, 10, f"=SUMIFS({B(5)},{B(3)},{c},{B(1)},{deb_w})", v["matched"], book.f["money"])
            book.formula(sm, at, 11, f"=SUMIFS({B(6)},{B(3)},{c},{B(1)},{deb_w},{B(7)},{fee_w})", v["fees"], book.f["money"])
            book.formula(sm, at, 12, f"=SUMIFS({B(6)},{B(3)},{c},{B(1)},{deb_w},{B(7)},\"<>\"&{fee_w})", v["missing"], book.f["money"])
            at += 1

    book.footer(sm, at + 1, w)

    # Checks.
    ck = book.sheet(w["checks"])
    book.header(ck, 0, [w["check"], w["expected"], w["found"], w["result"]], [54, 16, 16, 10])
    checks = [
        (w["c_sales_rows"], len(sales_rows), f"=COUNTA({_range(ws_sales, 1, 1, last_sales)})", Decimal(len(sales_rows))),
        (w["c_exp_rows"], len(exp_rows), f"=COUNTA({_range(ws_exp, 1, 1, last_exp)})", Decimal(len(exp_rows))),
    ]
    for cur, v in sales_totals.items():
        c = _q(cur)
        checks.append((w["c_collected"].format(c=cur), v["gross"],
                       f"=SUMIFS({S(8)},{S(4)},{c})+SUMIFS({S(9)},{S(4)},{c})", v["collected"] + v["owed"]))
        if v["bank_credits"] > 0:
            checks.append((w["c_credits"].format(c=cur), v["bank_credits"],
                           f"=SUMIFS({B(5)},{B(3)},{c},{B(1)},{cred_w})+SUMIFS({B(6)},{B(3)},{c},{B(1)},{cred_w})",
                           v["matched"] + v["unmatched"]))
    for cur, v in exp_totals.items():
        c = _q(cur)
        checks.append((w["c_paid"].format(c=cur), v["gross"],
                       f"=SUMIFS({E(8)},{E(4)},{c})+SUMIFS({E(9)},{E(4)},{c})", v["paid"] + v["open"]))
        if v["debits"] > 0:
            checks.append((w["c_bank"].format(c=cur), v["debits"],
                           f"=SUMIFS({B(5)},{B(3)},{c},{B(1)},{deb_w})+SUMIFS({B(6)},{B(3)},{c},{B(1)},{deb_w})",
                           v["matched"] + v["unmatched"]))
    for cur, cl, expr, exp_cl in tieout_checks:
        checks.append((w["c_tieout"].format(c=cur), cl, f"'{w['summary']}'!{expr[1:]}", exp_cl))
    checks.append((w["c_sum"], 0, None, Decimal(differ)))
    checks.append((w["c_net_gt_gross"], 0, None, Decimal(net_gt)))
    for i, (name, expected, formula, found) in enumerate(checks, start=1):
        ck.write_string(i, 0, name)
        book.money(ck, i, 1, expected)
        if formula:
            book.formula(ck, i, 2, formula, found, book.f["money"])
        else:
            book.money(ck, i, 2, found)
        tol = Decimal("0.02") if name.startswith(w["c_tieout"].split("{")[0]) else CENT
        ok = abs(Decimal(expected) - found) <= tol
        e_cell, f_cell = xl_rowcol_to_cell(i, 1), xl_rowcol_to_cell(i, 2)
        book.formula(ck, i, 3, f'=IF(ABS({e_cell}-{f_cell})<={tol},{_q(w["pass"])},{_q(w["fail"])})',
                     w["pass"] if ok else w["fail"], book.f["pass"] if ok else book.f["fail"])

    _write_exceptions(book, w, out)
    _write_sources(book, w, conn, sources)

    summary_lines = [
        f"{title}, {date_from.isoformat()} to {date_to.isoformat()}: {len(sales_rows)} sales rows, "
        f"{len(exp_rows)} expense rows, {len(bank_lines)} bank lines ({len(credits)} credits, {len(debits)} debits), "
        f"{len(out.rows)} exceptions."
    ]
    for cur, v in sales_totals.items():
        summary_lines.append(
            f"Sales {cur}: {v['count']} documents, gross {_fmt(v['gross'])}, collected {_fmt(v['collected'])}, "
            f"still owed {_fmt(v['owed'])}"
        )
    for cur, v in exp_totals.items():
        summary_lines.append(
            f"Expenses {cur}: {v['count']} documents, gross {_fmt(v['gross'])}, paid {_fmt(v['paid'])}, "
            f"no payment found {_fmt(v['open'])}; bank debits {_fmt(v['debits'])} "
            f"(matched {_fmt(v['matched'])}, bank fees {_fmt(v['fees'])}, missing invoice {_fmt(v['missing'])})"
        )
    if suggested:
        noun = "suggested match" if len(suggested) == 1 else "suggested matches"
        summary_lines.append(f"{len(suggested)} {noun} to review on the Suggested matches tab.")
    summary_lines.extend(_left_out_text(missing_s, picked_sales))
    summary_lines.extend(_left_out_text(missing_e, picked_exp))
    if reading:
        summary_lines.append(f"{reading} documents are still being read and may add rows.")
    return Built(filename=_file_name(title, date_from, date_to, w),
                 sources=sources, rows=len(all_rows),
                 summary={"rows": len(all_rows), "sales": len(sales_rows), "expenses": len(exp_rows),
                          "bank_lines": len(bank_lines), "exceptions": len(out.rows), "suggested": len(suggested),
                          "currencies": currencies, "title": title},
                 text="\n".join(summary_lines))


BUILDERS = {"expenses": build_expenses, "pnl": build_pnl, "reconciliation": build_reconciliation,
            "statements": build_statements}


# The meter, the row, the file.

def files_left(conn: Connection, team_id: int) -> int | None:
    """How many more files this team may make; None for no limit (a paid plan, or billing off)."""
    if not billing.billing_enabled() or usage.of_team(conn, team_id)["plan"] != "free":
        return None
    used = conn.execute(
        """select count(*) as n from generated_files
           where kind <> 'zip' and (status = 'ready' or (status = 'building' and created_at > now() - %s))""",
        [STALE_BUILD]).fetchone()["n"]
    return max(0, FREE_FILES - used)


def _parse_day(value, name: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError as e:
        raise ExportError(f"{name} must be a date as YYYY-MM-DD.") from e


def _card(row: dict) -> dict:
    """What the page shows of a file: never its sources or what it was asked."""
    return {"id": row["id"], "kind": row["kind"], "filename": row["filename"], "bytes": row["bytes"],
            "rows": (row["summary"] or {}).get("rows"), "created_at": row["created_at"].isoformat(),
            "expires_at": row["expires_at"].isoformat(), "documents": len(row["sources"] or [])}


def make(conn: Connection, *, team_id: int, user_id: int | None, kind: str, date_from, date_to,
         lang: str = "en", base_url: str = "", company=None, amounts: str = "net") -> tuple[dict, str]:
    """Makes one file (or finds the same one made from the same data). Returns its card and what the model reads.
    `company`: one of the user's own companies (name, alias or id) to count only its documents; None for all.
    Raises ExportError with words for the user."""
    if kind not in BUILDERS:
        raise ExportError(f"report must be one of {', '.join(REPORTS)}.")
    start, end = _parse_day(date_from, "date_from"), _parse_day(date_to, "date_to")
    if start > end:
        raise ExportError("date_from comes after date_to.")
    own = _company(conn, company)
    if amounts not in ("net", "gross"):
        raise ExportError("amounts must be 'net' or 'gross'.")
    params = {"date_from": start.isoformat(), "date_to": end.isoformat(), "lang": "fr" if lang == "fr" else "en",
              "company": own and own["id"], "amounts": amounts, "v": FORMAT_VERSION}
    export_id, same = _reserve(conn, team_id=team_id, user_id=user_id, kind=kind, params=params)
    if same is not None:
        return same

    def write(tmp_path: Path) -> tuple[Built, int]:
        # Every sheet from one snapshot: totals can't move between the sheets while the file is written.
        with conn.transaction():
            conn.execute("set transaction isolation level repeatable read, read only")
            version = conn.execute("select data_version from teams where id = %s", [team_id]).fetchone()["data_version"]
            book = Book(tmp_path, base_url)
            try:
                built = BUILDERS[kind](conn, book, words(lang), start, end, own, amounts)
            finally:
                book.close()
        return built, version

    return _produce(conn, export_id, kind, write)


def _reserve(conn: Connection, *, team_id: int, user_id: int | None, kind: str,
             params: dict) -> tuple[str | None, tuple[dict, str] | None]:
    """Takes a file's place in its own short transaction, so a second request at the same moment counts it. Returns
    (the new id, None), or (None, the card and text of the same file made from the same data, which costs nothing)."""
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, %s)", [EXPORT_LOCK, int(team_id)])
        version = conn.execute("select data_version from teams where id = %s", [team_id]).fetchone()["data_version"]
        same = conn.execute(
            """select * from generated_files
               where kind = %s and params = %s and data_version = %s and status = 'ready' and purged_at is null
                 and expires_at > now() order by created_at desc limit 1""",
            [kind, Jsonb(params), version]).fetchone()
        if same is not None and export_path(same["id"]).is_file():
            note = "(The same file as before: nothing changed since, so it did not count as a new file.)"
            return None, (_card(same), f"{(same['summary'] or {}).get('text', '')}\n{note}")
        # A zip of the user's own documents makes nothing new: it never counts as one of Free's files.
        left = None if kind == "zip" else files_left(conn, team_id)
        if left == 0:
            telemetry.record("limit.reached", kind="exports", limit=FREE_FILES)
            raise ExportError(f"The Free plan makes {FREE_FILES} sample files and both are used. Tell the user that "
                              "Essential or Pro make as many as they need (Plan, in the side bar).")
        export_id = secrets.token_hex(16)
        conn.execute(
            """insert into generated_files (id, team_id, user_id, kind, filename, params, expires_at)
               values (%s, %s, %s, %s, '', %s, now() + %s)""",
            [export_id, team_id, user_id, kind, Jsonb(params), timedelta(days=KEEP_DAYS)])
    return export_id, None


def _produce(conn: Connection, export_id: str, kind: str, write) -> tuple[dict, str]:
    """Writes the reserved file with `write(tmp_path) -> (Built, data version)` and makes it ready; on any failure
    the place goes back (status failed) and no bytes stay."""
    path = export_path(export_id)
    try:
        exports_dir().mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=exports_dir(), suffix=".xlsx.part", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            built, version = write(tmp_path)
            h = hashlib.sha256()
            with tmp_path.open("rb") as f:
                while chunk := f.read(65536):
                    h.update(chunk)
            digest = h.hexdigest()
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)
        summary = built.summary | {"text": built.text}
        row = conn.execute(
            """update generated_files set status = 'ready', filename = %s, bytes = %s, sha256 = %s, sources = %s,
                      summary = %s, data_version = %s
               where id = %s and purged_at is null returning *""",
            [built.filename, path.stat().st_size, digest, built.sources, Jsonb(summary), version, export_id]
        ).fetchone()
        if row is None:  # a source document was deleted while it was written
            path.unlink(missing_ok=True)
            raise ExportError("A document it read was deleted meanwhile. Ask again.")
        # A document deleted between the snapshot and now: its purge ran before the sources were saved.
        gone = conn.execute("select count(*) as n from unnest(%s::bigint[]) s(id) where not exists "
                            "(select 1 from documents d where d.id = s.id)", [built.sources]).fetchone()["n"]
        if gone:
            purge(conn, [export_id])
            raise ExportError("A document it read was deleted meanwhile. Ask again.")
    except BaseException:
        conn.execute("update generated_files set status = 'failed' where id = %s and status = 'building'",
                     [export_id])
        path.unlink(missing_ok=True)
        raise
    telemetry.record("export.made", kind=kind, rows=built.rows, bytes=row["bytes"])
    return _card(row), built.text


# Custom files: Python the model writes, run in the xlsx-sandbox container (classeur/xlsx_sandbox.py: no network,
# one team's data at a time, its own throwaway user per job). The numbers are whatever that code computed, so the file
# carries its code in a "How this was made" sheet and the card says to check the totals.

MAX_CODE_CHARS = 20_000


def _sandbox_error(result) -> str:
    parts = [f"the code did not make a file ({result.reason}): {result.error or 'no detail'}"]
    if result.problems:
        parts.append("unsafe content: " + "; ".join(result.problems[:5]))
    if result.stdout:
        parts.append("its output ended with: " + result.stdout[-1500:])
    if result.reason in ("error", "unsafe", "timeout", "memory"):
        parts.append("Fix the code and call make_custom_xlsx again: a failed attempt costs nothing.")
    return " ".join(parts)


def make_custom(conn: Connection, *, team_id: int, user_id: int | None, title: str, code: str,
                lang: str = "en", base_url: str = "") -> tuple[dict, str]:
    from classeur import xlsx_sandbox  # duckdb, only where the sandbox is used

    if not xlsx_sandbox.enabled():
        raise ExportError("Custom Excel files are not switched on here: use make_xlsx (expenses or pnl) instead.")
    title = " ".join(str(title or "").split())[:80]
    if not title:
        raise ExportError("title is required: a short name for the file.")
    if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE_CHARS:
        raise ExportError(f"code is required, at most {MAX_CODE_CHARS:,} characters of Python.")
    lang = "fr" if lang == "fr" else "en"
    params = {"title": title, "code": hashlib.sha256(code.encode()).hexdigest(), "lang": lang, "v": FORMAT_VERSION}
    export_id, same = _reserve(conn, team_id=team_id, user_id=user_id, kind="custom", params=params)
    if same is not None:
        return same
    w = words(lang)

    def write(tmp_path: Path) -> tuple[Built, int]:
        result = xlsx_sandbox.run(conn, code, timeout_s=45, base_url=base_url, trace_title=w["trace_title"],
                                  trace_note=w["trace_note"].format(day=datetime.now(timezone.utc).date().isoformat()),
                                  footer_text=w["footer"], footer_url=w["footer_url"])
        if not result.ok:
            raise ExportError(_sandbox_error(result))
        # Prefer data_version and sources captured inside build_snapshot()'s REPEATABLE READ transaction so documents
        # added while waiting for the sandbox lock are always tracked for deletion purge.
        version = (result.data_version if result.data_version is not None else
                   conn.execute("select data_version from teams where id = %s", [team_id]).fetchone()["data_version"])
        sources = (result.sources if result.sources is not None else
                   [r["id"] for r in conn.execute("select id from documents order by id")])
        tmp_path.write_bytes(result.xlsx)
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", title) + ".xlsx"
        text = (f"Custom file ready: {name}, made by your code (it is kept in the file's '{w['trace_title']}' sheet). "
                "Tell the user what is in it and that the totals come from code they can check."
                + (f"\nThe code printed: {result.stdout[-1500:]}" if result.stdout else ""))
        return Built(filename=name, sources=sources, summary={"title": title, "custom": True}, text=text), version

    return _produce(conn, export_id, "custom", write)


# Zips: the user's own files, as they were uploaded, picked by the chat (e.g. "all the invoices of last month").

def _zip_name(name: str, doc_id: int) -> str:
    return (re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", name or "").strip(" .") or f"document-{doc_id}")[:150]


def make_zip(conn: Connection, *, team_id: int, user_id: int | None, title: str, document_ids) -> tuple[dict, str]:
    """One .zip of these documents, numbered in the order given. Raises ExportError with words for the model."""
    from classeur.store import file_path  # store imports this module

    title = " ".join(str(title or "").split())[:80]
    if not title:
        raise ExportError("title is required: a short name for the zip, like 'Invoices November 2026'.")
    if not isinstance(document_ids, list) or not document_ids:
        raise ExportError("document_ids is required: the ids of the documents to put in the zip (find them with sql).")
    try:
        ids = list(dict.fromkeys(int(i) for i in document_ids))
    except (TypeError, ValueError) as e:
        raise ExportError("document_ids must be whole numbers: documents.id values.") from e
    if len(ids) > MAX_ZIP_DOCUMENTS:
        raise ExportError(f"At most {MAX_ZIP_DOCUMENTS} documents in one zip: narrow the dates or split it.")
    found = {r["id"]: r for r in conn.execute(
        "select id, sha256, filename from documents where id = any(%s)", [ids])}
    unknown = [i for i in ids if i not in found]
    if len(unknown) == len(ids):
        raise ExportError("None of these ids is one of the user's documents. Check them with sql.")
    params = {"title": title, "documents": sorted(found)}
    export_id, same = _reserve(conn, team_id=team_id, user_id=user_id, kind="zip", params=params)
    if same is not None:
        return same

    def write(tmp_path: Path) -> tuple[Built, int]:
        version = conn.execute("select data_version from teams where id = %s", [team_id]).fetchone()["data_version"]
        sources, missing = [], []
        total_bytes = 0
        max_zip_bytes = 250 << 20
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
            for doc_id in (i for i in ids if i in found):
                d = found[doc_id]
                fp = file_path(d["sha256"]) if d["sha256"] else None
                if fp is None or not fp.is_file():
                    missing.append(d["filename"] or f"document {doc_id}")
                    continue
                size = fp.stat().st_size
                if total_bytes + size > max_zip_bytes:
                    raise ExportError(f"These documents exceed the {max_zip_bytes >> 20} MB zip limit: narrow the selection or split it.")
                total_bytes += size
                sources.append(doc_id)
                z.write(fp, f"{len(sources):03d} {_zip_name(d['filename'], doc_id)}")
        if not sources:
            raise ExportError("None of these documents has its original file any more.")
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", title) + ".zip"
        text = f"Zip ready: {name}, {len(sources)} document(s), numbered in the order given."
        if unknown:
            text += f" Left out, not the user's documents: ids {unknown[:20]}."
        if missing:
            text += f" Left out, original file missing: {', '.join(missing[:10])}."
        return Built(filename=name, sources=sources, summary={"title": title, "documents": len(sources)},
                     text=text, rows=len(sources)), version

    return _produce(conn, export_id, "zip", write)


def purge(conn: Connection, export_ids: list[str]) -> int:
    """Removes these files' bytes and empties their rows, which stay to count Free's files. Team-scoped or superuser."""
    if not export_ids:
        return 0
    rows = conn.execute(
        """update generated_files set purged_at = now(), sources = '{}', params = '{}', summary = '{}'
           where id = any(%s) and purged_at is null returning id""", [export_ids]).fetchall()
    for r in rows:
        export_path(r["id"]).unlink(missing_ok=True)
    return len(rows)


def purge_for_documents(conn: Connection, document_ids: list[int]) -> list[str]:
    """Inside the delete's transaction: empties the rows of the files that read any of these documents, and returns
    their ids, so the bytes go once the delete has committed (unlink_exports)."""
    if not document_ids:
        return []
    rows = conn.execute(
        """update generated_files set purged_at = now(), sources = '{}', params = '{}', summary = '{}'
           where sources && %s::bigint[] and purged_at is null returning id""", [list(document_ids)]).fetchall()
    return [r["id"] for r in rows]


def unlink_exports(export_ids: list[str]) -> None:
    for export_id in export_ids:
        export_path(export_id).unlink(missing_ok=True)


def purge_expired(admin: Connection) -> int:
    """As the superuser, every team: files past KEEP_DAYS go, and 'building' rows a crash left behind fail. Also
    removes bytes no row points to any more (a crash between the write and the row)."""
    ids = [r["id"] for r in admin.execute(
        "select id from generated_files where purged_at is null and expires_at <= now()")]
    n = purge(admin, ids)
    admin.execute("update generated_files set status = 'failed' where status = 'building' and created_at < now() - %s",
                  [STALE_BUILD])
    folder = exports_dir()
    if folder.is_dir():
        live = {r["id"] for r in admin.execute("select id from generated_files where purged_at is null "
                                               "and status in ('ready', 'building')")}
        for path in folder.iterdir():
            stem = path.name.split(".", 1)[0]
            old = path.stat().st_mtime < (datetime.now().timestamp() - STALE_BUILD.total_seconds())
            if old and (stem not in live):
                path.unlink(missing_ok=True)
    if n:
        telemetry.record("export.expired", files=n)
    return n


def team_export_ids(conn: Connection, team_id: int) -> list[str]:
    """Before a team is deleted (superuser): its files, to unlink once the rows are gone."""
    return [r["id"] for r in conn.execute("select id from generated_files where team_id = %s", [team_id])]


def list_files(conn: Connection, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        """select * from generated_files where status = 'ready' and purged_at is null and expires_at > now()
           order by created_at desc limit %s""", [limit]).fetchall()
    return [_card(r) for r in rows]


def get_file(conn: Connection, export_id: str) -> dict | None:
    """The team's ready file, or None (unknown, another team's, expired or removed: all look the same)."""
    if not ID.fullmatch(export_id or ""):
        return None
    row = conn.execute("""select * from generated_files where id = %s and status = 'ready' and purged_at is null
                          and expires_at > now()""", [export_id]).fetchone()
    if row is None or not export_path(row["id"]).is_file():
        return None
    return row


def documents_zip(conn: Connection, row: dict, dest: Path) -> int:
    """The documents the file read, numbered as its File # column, read again through the team's rule. Returns how
    many went in."""
    from classeur.store import file_path  # store imports this module

    docs = {r["id"]: r for r in conn.execute("select id, sha256, filename from documents where id = any(%s)",
                                             [list(row["sources"])])}
    n = 0
    total_bytes = 0
    max_zip_bytes = 250 << 20
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
        for number, doc in enumerate(row["sources"], start=1):
            d = docs.get(doc)
            if d is None:
                continue
            fp = file_path(d["sha256"])
            if not fp.is_file():
                continue
            size = fp.stat().st_size
            if total_bytes + size > max_zip_bytes:
                raise ExportError(f"Documents archive exceeds the {max_zip_bytes >> 20} MB limit.")
            total_bytes += size
            name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", d["filename"]).strip(" .") or f"document-{doc}"
            z.write(fp, f"{number:03d} {name[:150]}")
            n += 1
    return n


# The chat's tool.

TOOL_NAME = "make_xlsx"


def tool_spec() -> dict:
    from classeur.agent_tools import _tool  # store imports this module; agent_tools imports half the app

    return _tool(
        TOOL_NAME,
        "Make a verified downloadable Excel workbook (.xlsx) from the user's documents, with live Excel formulas "
        "(SUMIFS/COUNTIFS), clickable links back to every source document, a Sources tab, deduplicated bank statements, "
        "and automated checks. ALWAYS prefer this tool over make_custom_xlsx for monthly reconciliations, expense "
        "reconciliations, invoice-to-bank matching, proof workbooks, P&Ls, and property statements, even when the user "
        "names a specific bank (such as ProCredit or Qonto) or asks for source proof, exceptions, or unpaid invoices. "
        "Call make_xlsx directly without running exploratory sql loops over every invoice or bank line first (only "
        "query sql first when you need the months covered by uploaded spreadsheets for report 'statements', or to "
        "check an own company name). report 'reconciliation': full monthly reconciliation covering BOTH Money In "
        "(sent sales invoices and bank credits) AND Money Out (received invoices, receipts, credit notes, bank debits, "
        "bank fees separated from missing invoices), a Bank statement tie-out (Opening + Credits - Debits = Closing), "
        "Suggested matches (including foreign-currency card charges), Exceptions, Checks, and Sources; use this whenever "
        "the user asks for all invoices and receipts vs a bank statement or a full monthly close. report 'expenses': "
        "expense-only reconciliation of received bills and bank debits. report 'pnl': revenue (invoices sent) and "
        "expenses (invoices received) by month and counterparty, net of tax (or amounts='gross' when asked for taxes "
        "included). report 'statements': the income statements inside the Excel workbooks the user uploaded (hotel or "
        "property budgets, management accounts: P&L lines under month columns), side by side per property with a "
        "Portfolio total, every number taken from its cell; use it when the user's P&L or budget figures are in their "
        "own spreadsheets, or asks for a portfolio, consolidated or per-property P&L; pick dates that cover the "
        "workbooks' months (find them in elements first). When the user names one of their own companies (Who I am), "
        "pass it as company: only that company's documents are counted. The file appears as a download card under your "
        "answer: never write a link or a file path. Tell the user the totals the tool returns, the exceptions count "
        "and anything it says was not counted. If the user gives no dates, use the current year so far. What the tool "
        "cannot do: leave out or add single invoices, or change how a document was read. When something is counted "
        "wrongly, the fix is in the data: propose a correction (correct_record, for example own_entity_id for the "
        "company or direction) or tell the user to add the company in Who I am, then make the file again. Never "
        "promise a re-run that leaves out chosen invoices.",
        {"report": {"type": "string", "enum": list(REPORTS)},
         "date_from": {"type": "string", "description": "first day, YYYY-MM-DD"},
         "date_to": {"type": "string", "description": "last day, YYYY-MM-DD (included)"},
         "company": {"type": "string", "description": "optional: one of the user's own companies (entities with "
                                                      "is_me), by name, to count only its documents. Pass it when the "
                                                      "user names a company, when reconciling a bank statement that "
                                                      "belongs to one company, or when regenerating an earlier "
                                                      "workbook with the same scope; do not carry it over to an "
                                                      "unrelated new request"},
         "language": {"type": "string", "enum": ["en", "fr"],
                      "description": "the language the user writes in; the file is written in it"},
         "amounts": {"type": "string", "enum": ["net", "gross"],
                     "description": "pnl only: 'net' of tax (default) or 'gross', taxes included, when the user "
                                    "asks for it or can't reclaim the taxes"}},
        ["report", "date_from", "date_to"])


def run_tool(conn: Connection, args: dict, *, team_id: int, user_id: int | None, lang: str,
             base_url: str):
    from classeur.agent_tools import ToolResult

    unknown = set(args) - {"report", "date_from", "date_to", "company", "language", "amounts"}
    if unknown:
        return ToolResult(f"error: unexpected argument {sorted(unknown)[0]!r}", "error")
    # The file speaks the language of the question; the app's language when the model gives none.
    lang = args["language"] if args.get("language") in ("en", "fr") else lang
    try:
        card, text = make(conn, team_id=team_id, user_id=user_id, kind=args.get("report", ""),
                          date_from=args.get("date_from"), date_to=args.get("date_to"), lang=lang, base_url=base_url,
                          company=args.get("company"), amounts=args.get("amounts") or "net")
    except ExportError as e:
        return ToolResult(f"error: {e}", "error")
    return ToolResult(f"File ready: {card['filename']}. The user downloads it from the card under your answer.\n{text}",
                      f"{card['filename']}", file=card)



CUSTOM_TOOL_NAME = "make_custom_xlsx"


def custom_tool_spec() -> dict:
    from classeur import xlsx_sandbox
    from classeur.agent_tools import _tool

    return _tool(
        CUSTOM_TOOL_NAME,
        "Make a custom downloadable Excel file by writing Python that reads the user's data and writes the workbook. "
        "NEVER use this tool for monthly reconciliations, expense reconciliations, invoices and receipts vs bank "
        "statements, unpaid-invoice checks, P&Ls from invoices, or consolidated property statements: ALWAYS use "
        "make_xlsx (report 'reconciliation', 'expenses', 'pnl', or 'statements') for those, even if the user names a "
        "specific bank or asks for source proof, exceptions, or checks. Use make_custom_xlsx ONLY for layouts "
        "make_xlsx genuinely cannot produce (such as supplier rankings, custom charts, VAT breakdowns by "
        "rate/country, or ad-hoc multi-table comparisons). Never write ad-hoc keyword or string-matching code to link "
        "invoices to bank lines: rely on payment_evidence and invoice_payments as stored, or use "
        "make_xlsx(report='reconciliation') instead. Write live Excel formulas (=SUM, =SUMIFS, =COUNTIFS) for totals and "
        "summary rows rather than hardcoding Python sums. Your code runs in a locked sandbox with no network and no "
        "files: only the helpers below. Every number must come from sql(); never type a number yourself. One currency "
        "per column or block: never add up or convert across currencies. Formulas only with plain functions (SUM, "
        "AVERAGE, IF, ROUND, SUMIFS, COUNTIF, VLOOKUP and similar). Charts with wb.add_chart are welcome. When the "
        "user's figures are in spreadsheets they uploaded (Excel, CSV), read them from sheet_rows: look at a sheet's "
        "first rows and its column names before you sum anything, and keep the workbook's own labels. Do not call "
        "wb.close(). Keep sheet names under 31 characters. If the call comes back with an error, fix the code and "
        "call again (a failed attempt costs nothing). The file appears as a download card under your answer: never "
        "write a link. The code is kept in the file, in its own sheet.\n"
        + xlsx_sandbox.describe()
        + "\nExample:\nws = wb.add_worksheet('Suppliers')\nrows = sql(\"select e.name as supplier, r.currency, "
        "count(*) as invoices, sum(r.amount_gross) as total from records r join entities e on e.id = r.counterparty "
        "where r.type in ('invoice', 'receipt') and r.direction = 'received' group by 1, 2 order by total desc\")"
        "\ntable(ws, rows, money=['total'])",
        {"title": {"type": "string", "description": "the file's name, a few words"},
         "code": {"type": "string", "description": "Python using sql(), wb and table()"},
         "language": {"type": "string", "enum": ["en", "fr"], "description": "the language the user writes in"}},
        ["title", "code"])


def run_custom_tool(conn: Connection, args: dict, *, team_id: int, user_id: int | None, lang: str, base_url: str):
    from classeur.agent_tools import ToolResult

    unknown = set(args) - {"title", "code", "language"}
    if unknown:
        return ToolResult(f"error: unexpected argument {sorted(unknown)[0]!r}", "error")
    lang = args["language"] if args.get("language") in ("en", "fr") else lang
    try:
        card, text = make_custom(conn, team_id=team_id, user_id=user_id, title=args.get("title", ""),
                                 code=args.get("code", ""), lang=lang, base_url=base_url)
    except ExportError as e:
        return ToolResult(f"error: {e}", "error")
    return ToolResult(f"File ready: {card['filename']}. The user downloads it from the card under your answer.\n{text}",
                      card["filename"], file=card)


ZIP_TOOL_NAME = "make_zip"


def zip_tool_spec() -> dict:
    from classeur.agent_tools import _tool

    return _tool(
        ZIP_TOOL_NAME,
        "Make a downloadable .zip of the user's own documents, the original files as they were uploaded. Use it when "
        "the user asks to download, gather, export, send or zip documents themselves, e.g. 'give me all the invoices "
        "of last month' or 'the receipts from my trip to Lyon'. First find the documents with sql (for records: "
        "select distinct r.document_id ... from records r where ...; mind the direction when the user says invoices "
        "received or sent), then pass their ids, ordered as the user would file them (usually by date). Do not "
        "make an Excel file for this unless the user also asks for one. The zip appears as a download card under "
        "your answer: never write a link or a file path. Tell the user how many documents are in it, what period or "
        "filter you used, and anything the tool says was left out.",
        {"title": {"type": "string", "description": "the zip's name, a few words in the user's language, e.g. "
                                                    "'Invoices November 2026'"},
         "document_ids": {"type": "array", "items": {"type": "integer"},
                          "description": f"documents.id values, at most {MAX_ZIP_DOCUMENTS}"}},
        ["title", "document_ids"])


def run_zip_tool(conn: Connection, args: dict, *, team_id: int, user_id: int | None):
    from classeur.agent_tools import ToolResult

    unknown = set(args) - {"title", "document_ids"}
    if unknown:
        return ToolResult(f"error: unexpected argument {sorted(unknown)[0]!r}", "error")
    try:
        card, text = make_zip(conn, team_id=team_id, user_id=user_id, title=args.get("title", ""),
                              document_ids=args.get("document_ids"))
    except ExportError as e:
        return ToolResult(f"error: {e}", "error")
    return ToolResult(f"File ready: {card['filename']}. The user downloads it from the card under your answer.\n{text}",
                      card["filename"], file=card)
