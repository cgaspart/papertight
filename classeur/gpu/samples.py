"""Generated scanned invoices for the speed benchmark: no real data, and the same pages on every GPU."""
import io
import random
from datetime import datetime, timezone

import pypdfium2 as pdfium
from fpdf import FPDF
from PIL import Image

SELLERS = ("Atelier Moreau SARL", "Studio Lumen SAS", "Garage Petit & Fils", "Boulangerie Ferrand",
           "Cabinet Roux Conseil", "Imprimerie Vidal")
CLIENTS = ("ACME SAS", "Lumen Studio", "Hôtel des Arts", "Mairie de Lyon", "NordicData EOOD", "Café du Port")
ITEMS = ("Retouche photo (lot 12)", "Impression fine art A2", "Encadrement chêne", "Maintenance mensuelle",
         "Déplacement Lyon", "Conseil stratégique (jour)", "Hébergement serveur", "Licence logiciel annuelle",
         "Formation équipe", "Pièces détachées")


def _invoice(rng: random.Random, n: int) -> bytes:
    pdf = FPDF()
    pdf.set_creation_date(datetime(2026, 1, 1, tzinfo=timezone.utc))  # fixed, so a seed always gives the same pages
    pdf.add_page()
    pdf.set_font("helvetica", "B", 16)
    pdf.cell(0, 10, f"FACTURE N° F-2026-{n:04d}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("helvetica", size=10)
    siren = rng.randrange(100_000_000, 999_999_999)
    for line in (f"{rng.choice(SELLERS)} - {rng.randrange(1, 99)} rue des Tanneurs, 69002 Lyon",
                 f"SIRET {siren} 000{rng.randrange(10, 99)} - TVA FR{rng.randrange(10, 99)}{siren}",
                 f"Client : {rng.choice(CLIENTS)}",
                 f"Date : {rng.randrange(1, 28):02d}/{rng.randrange(1, 12):02d}/2026"):
        pdf.cell(0, 6, line, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    total = 0
    for row in [("Désignation", "Qté", "PU HT", "Total HT")] + [None] * rng.randrange(3, 9):
        if row is None:
            qty, unit = rng.randrange(1, 9), rng.randrange(1500, 50000) / 100
            total += qty * unit
            row = (rng.choice(ITEMS), str(qty), f"{unit:.2f}".replace(".", ","), f"{qty * unit:.2f}".replace(".", ","))
        for width, value in zip((90, 20, 35, 35), row):
            pdf.cell(width, 8, value, border=1)
        pdf.ln()
    pdf.ln(3)
    for label, value in (("Total HT", total), ("TVA 20 %", total * 0.2), ("Total TTC", total * 1.2)):
        pdf.cell(145, 7, label, align="R")
        pdf.cell(35, 7, f"{value:.2f} EUR".replace(".", ","), align="R", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def make_samples(n: int, seed: int = 7) -> list[tuple[str, bytes]]:
    """n one-page invoices made to look scanned: 150 dpi, turned 0.5–2°, JPEG quality 70, 2000 px long."""
    rng = random.Random(seed)
    out = []
    for i in range(1, n + 1):
        pdf = pdfium.PdfDocument(_invoice(rng, i))
        try:
            img = pdf[0].render(scale=150 / 72).to_pil().convert("L")
        finally:
            pdf.close()
        img = img.rotate(rng.uniform(0.5, 2) * rng.choice((-1, 1)), expand=True, fillcolor=255,
                         resample=Image.Resampling.BICUBIC)
        jpeg = io.BytesIO()
        img.save(jpeg, "JPEG", quality=70)
        img = Image.open(jpeg)
        scale = 2000 / max(img.size)
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.Resampling.LANCZOS)
        png = io.BytesIO()
        img.save(png, "PNG")
        out.append((f"sample-{i:03d}.png", png.getvalue()))
    return out
