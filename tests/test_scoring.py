import pytest

from classeur.gpu.bench import report_rows, run_accuracy
from classeur.gpu.scoring import field_found, number_recall, score
from classeur.gpu.session import Session
from classeur.readers import Element
from classeur.store import add_file
from tests.helpers import make_pdf


@pytest.fixture
def conn(admin):
    """The owner's tools run as the superuser: ocr_runs and eval_runs are not the app's to read."""
    return admin


GPU = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="h", ssh_port=22, gpu="RTX-4090",
              price_per_hr=0.35)


def test_amounts_dates_and_names_are_found_in_ocr_text():
    assert field_found("1234.56", "Total TTC : 1 234,56 €")
    assert field_found("2026-10-03", "Date : 03/10/2026")
    assert field_found("F-2026-0142", "FACTURE N° F-2026-0142")
    assert field_found("ACME SAS", "acme  sas · 12 rue Oberkampf")
    assert not field_found("1234.56", "Total 1234.65")
    assert not field_found("2026-10-03", "Date : 10/03/2026")  # 10 March, not 3 October


def test_score_is_the_share_of_answers_found():
    answers = [{"document_id": 1, "page": 1, "fields": {"number": "F-1", "total": "300.00"}},
               {"document_id": 2, "page": 1, "fields": {"number": "F-2", "total": "50.00"}}]
    texts = {(1, 1): "Facture F-1 Total 300,00 €", (2, 1): "Facture F-2 Total 5,00 €"}
    assert score(answers, texts) == {"number": 1.0, "total": 0.5}


def test_accuracy_is_recorded(conn, data_dir):
    doc_id, _ = add_file(conn, make_pdf(["Facture F-1"]), "f.pdf")
    answers = [{"document_id": doc_id, "page": 1, "fields": {"number": "F-1"}}]
    ocr = lambda data, mime, pages: [Element("text", "Facture F-1", page=1, method="ocr:olmocr")]
    run_accuracy(conn, GPU, answers, ocr=ocr)
    assert report_rows(conn)[0]["accuracy"] == {"number": 1.0}


def test_number_recall_ignores_formats_and_order():
    assert number_recall("Total 1,234.56 EUR · 2 lines · 1,234.56 · 30/09/2026",
                         "2026-09-30, 2 lines, total 1 234,56 €") == (5, 6)  # one 1,234.56 missing


def test_a_page_read_perfectly_scores_full_recall():
    # A brokerage table row (made up): cells separated by spaces must stay separate numbers on both sides.
    row = "ACME 40 312.75 12,510.00 -87.42 0.00 2,000.00"
    assert number_recall(row, row) == (6, 6)  # 40, 312.75, 12,510.00, 87.42, 0.00, 2,000.00


def test_a_digital_pdf_is_scored_against_its_own_text_layer(conn, data_dir):
    doc_id, _ = add_file(conn, make_pdf(["Cash 1,234.56 EUR on 30/09/2026"]), "statement.pdf")
    ocr = lambda data, mime, pages: [Element("text", "Cash 1 234,56 EUR on 30/09/2026", page=1, method="ocr:olmocr")]
    run_accuracy(conn, GPU, [{"document_id": doc_id, "check": "text_layer"}], ocr=ocr)
    assert report_rows(conn)[0]["accuracy"] == {"number_recall": 1.0}


def test_formats_from_your_invoices_are_found():
    # Formats seen while drafting the answer key (Task 10); the values are made up.
    assert field_found("4710", "VAT-free total EUR 4 710")
    assert field_found("0000000042", "Number: 0000000042")
    assert field_found("1234.56", "Total (Card) | €1,234.56 |")
    assert field_found("2025-09-12", "Date de la réservation : 12 septembre 2025, 10 h 30 (GMT+1)")
    assert field_found("2025-02-03", "Invoice Date: 03-Feb-2025")
    assert field_found("2025-06-14", "Date of issue June 14, 2025")
    assert not field_found("2025-06-14", "Date of issue June 4, 2025")
    assert not field_found("4710", "VAT-free total EUR 4 711")


def test_a_letter_spaced_barcode_caption_counts_as_its_code():
    # A receipt's text layer spaces its Code 39 caption out, and the engine reads the code (Task 10). Made-up code.
    assert number_recall("* 2 0 2 5 0 1 0 2 R 1 2 3 4 5 6 7 8 9 0 *", "*20250102R1234567890*") == (2, 2)
