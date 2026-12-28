"""Re-record the invoice PDF text-parity fixture from Accounted (PLAN 4.6, §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_pdf.py         # writes invoicing/invoice_pdf.expected.json.gz

Fixtures under services/api/src/api/tests/parity/invoicing/ (test_parity_invoice_pdf.py):

- invoice_pdf: invoicing_pdf_oracle.ts#renderInvoicePdfCase (renderInvoicePdfBuffer) against
  api.invoices.render_invoice_pdf.render_invoice_pdf_buffer;
- bank_payment_qr_symbol: bank-payment-qr.ts#bankPaymentQrSymbol (api.invoices.bank_payment_qr);
- resolve_invoice_payment_qr: payment-qr.ts#resolveInvoicePaymentQr (api.invoices.payment_qr);
- invoice_pdf_filename, payment_confirmation_pdf_filename: pdf-filename.ts (api.invoices.pdf_filename);
- pdf_text_fit: invoicing_pdf_oracle.ts#textFit over pdf/text-fit.ts (api.invoices.pdf_parts);
- format_pdf_amount: pdf/format.ts#formatPdfAmount (api.invoices.pdf_parts).

Each case is one seeded document: every document type and status the template branches on, both languages, SEK and
foreign currencies with their SEK rows, mixed VAT rates, text rows, discounts, ROT/RUT and grön teknik underlag,
long notes split in paragraphs, every payment method and QR mode, the fonts, header and footer text, the notices, and
invoices long enough to run over several pages. The recording is the PDF itself (base64), the resolved QR code and
the page count; the parity test extracts the text of both PDFs with pypdfium2.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PDF_HOOKS = HERE / "invoicing_pdf_hooks.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing/invoice_pdf.expected.json.gz"
SEED = 20261122

WORDS = (
  "Konsulttjänst Utveckling Projektledning Support Licens Installation Material Resa Workshop Utbildning "
  + "Granskning Rådgivning Underhåll Hosting Design Analys Översättning Fönsterputs Städning Målning"
).split()


def company(rng: random.Random, **over: object) -> dict[str, object]:
  base: dict[str, object] = {
    "company_id": "00000000-0000-4000-8000-0000000000c1",
    "company_name": rng.choice(["Oppy Sverige AB", "Byggare Bob AB", "Konsult & Co", "Ålands Fönster HB"]),
    "org_number": rng.choice(["5560360793", "556036-0793", "8001011234"]),
    "address_line1": "Storgatan 1",
    "address_line2": rng.choice([None, "Box 12"]),
    "postal_code": "111 22",
    "city": "Stockholm",
    "country": "SE",
    "email": rng.choice([None, "faktura@example.se"]),
    "phone": rng.choice([None, "08-123 45 67"]),
    "vat_registered": True,
    "vat_number": "SE556036079301",
    "f_skatt": rng.choice([True, False]),
    "bankgiro": rng.choice(["5050-1055", "123-4567", None]),
    "plusgiro": rng.choice([None, "4 89 52-7"]),
    "swish": rng.choice([None, "1231181189", "0701234567"]),
    "invoice_show_swish": rng.choice([None, True, False]),
    "clearing_number": rng.choice([None, "8327"]),
    "account_number": "9 123 456-7",
    "bank_name": rng.choice([None, "Swedbank"]),
    "iban": rng.choice([None, "SE4550000000058398257466"]),
    "bic": rng.choice([None, "ESSESESS"]),
    "invoice_payment_accounts": {"EUR": {"iban": "SE4550000000058398257466", "bic": "ESSESESS", "bank_name": "SEB"}},
    "invoice_show_ocr": rng.choice([None, True, False]),
    "invoice_qr_mode": rng.choice([None, "auto", "bank_app", "swish", "none"]),
    "ore_rounding": rng.choice([None, True, False]),
    "invoice_font_family": rng.choice([None, "Helvetica", "Source Sans 3", "Source Serif 4", "Times-Roman", "Courier"]),
    "invoice_primary_color": rng.choice([None, "#123456"]),
    "invoice_accent_color": rng.choice([None, "#777777"]),
    "invoice_header_text": rng.choice([None, "Tack för att du handlar hos oss"]),
    "invoice_footer_text": rng.choice([None, "Styrelsens säte: Stockholm"]),
    "invoice_late_fee_text": rng.choice([None, "Dröjsmålsränta enligt räntelagen."]),
    "invoice_credit_terms_text": rng.choice([None, "Betalningsvillkor 30 dagar netto."]),
    "invoice_show_logo": True,
    "logo_url": None,
  }
  base.update(over)
  return base


def item(rng: random.Random, rate: float, **over: object) -> dict[str, object]:
  qty = rng.choice([1, 2, 3, 1.5, 10, 0.25])
  price = rng.choice([100, 1250, 14000, 99.9, 333.33, 0.5])
  discount = rng.choice([None, None, 0, 10, 12.5])
  line_total = round(qty * price * (1 - (discount or 0) / 100), 2)
  base: dict[str, object] = {
    "description": " ".join(rng.choice(WORDS) for _ in range(rng.choice([1, 2, 4, 12]))),
    "quantity": qty,
    "unit": rng.choice(["st", "tim", "kvm", "", "dag"]),
    "unit_price": price,
    "line_total": line_total,
    "vat_rate": rate,
    "vat_amount": round(line_total * rate / 100, 2),
    "discount_percent": discount,
    "line_type": "product",
    "sort_order": 0,
  }
  base.update(over)
  return base


def invoice_for(items: list[dict[str, object]], rng: random.Random, **over: object) -> dict[str, object]:
  billable = [i for i in items if i.get("line_type") != "text"]
  subtotal = round(sum(float(i["line_total"]) for i in billable), 2)  # type: ignore[arg-type]
  vat = round(sum(float(i["vat_amount"]) for i in billable), 2)  # type: ignore[arg-type]
  base: dict[str, object] = {
    "id": "00000000-0000-4000-8000-00000000a001",
    "invoice_number": str(rng.randint(1000, 99999)),
    "invoice_date": "2026-07-21",
    "due_date": "2026-08-20",
    "delivery_date": rng.choice([None, "2026-07-21", "2026-07-01"]),
    "currency": "SEK",
    "status": "sent",
    "document_type": "invoice",
    "subtotal": subtotal,
    "vat_amount": vat,
    "total": round(subtotal + vat, 2),
    "vat_treatment": "standard_25",
    "your_reference": rng.choice([None, "Anna Andersson"]),
    "our_reference": rng.choice([None, "Bo Berg"]),
    "invoice_marking": rng.choice([None, " PO-4711 "]),
    "notes": rng.choice([None, "Tack för förtroendet!", "Första stycket.\n\nAndra stycket med mer text.\nRad två.\n\n\nTredje."]),
    "payment_link_url": rng.choice([None, "https://pay.example.com/invoice/abcdef0123456789abcdef0123456789"]),
    "qr_mode": rng.choice([None, None, "bank_app", "payment_link"]),
    "deduction_total": 0,
    "paid_amount": None,
    "remaining_amount": None,
    "paid_at": None,
  }
  base.update(over)
  return base


def customer(rng: random.Random, **over: object) -> dict[str, object]:
  base: dict[str, object] = {
    "id": "00000000-0000-4000-8000-00000000b001",
    "name": rng.choice(["Kund ÅÄÖ AB", "Privatperson Svensson", "Acme GmbH"]),
    "customer_type": rng.choice(["company", "individual"]),
    "address_line1": "Kundvägen 5",
    "address_line2": None,
    "postal_code": "222 33",
    "city": "Malmö",
    "country": "SE",
    "org_number": rng.choice([None, "5567037485"]),
    "vat_number": rng.choice([None, "SE556703748501"]),
    "customer_number": rng.choice([None, "K-1001"]),
    "language": rng.choice([None, "sv", "en"]),
  }
  base.update(over)
  return base


def cases() -> list[dict[str, object]]:
  rng = random.Random(SEED)
  out: list[dict[str, object]] = []

  def add(inv: dict[str, object], cust: dict[str, object], items: list[dict[str, object]], comp: dict[str, object], **opts: object) -> None:
    out.append({"invoice": inv, "customer": cust, "items": items, "company": comp, **opts})

  for status in ("draft", "sent", "paid", "partially_paid", "cancelled", "credited", "overdue"):
    for _ in range(3):
      items = [item(rng, rng.choice([25, 25, 12, 6])) for _ in range(rng.randint(1, 5))]
      if rng.random() < 0.4:
        items.insert(
          1,
          {
            "description": rng.choice(["Fritext: leverans enligt avtal", ""]),
            "line_type": "text",
            "quantity": 0,
            "unit_price": 0,
            "line_total": 0,
            "vat_amount": 0,
            "vat_rate": None,
          },
        )
      inv = invoice_for(items, rng, status=status)
      if status == "draft":
        inv["invoice_number"] = rng.choice([None, inv["invoice_number"]])
      if status in ("paid", "partially_paid"):
        inv["paid_at"] = "2026-08-01T10:00:00+00:00"
        inv["paid_amount"] = inv["total"] if status == "paid" else 100
        inv["remaining_amount"] = 0 if status == "paid" else round(float(inv["total"]) - 100, 2)  # type: ignore[arg-type]
      add(inv, customer(rng), items, company(rng), isPreview=rng.random() < 0.15)

  for doc_type in ("proforma", "quote", "delivery_note"):
    for lang in ("sv", "en"):
      items = [item(rng, 25) for _ in range(3)]
      inv = invoice_for(items, rng, document_type=doc_type, valid_until="2026-09-30" if doc_type == "quote" else None)
      add(inv, customer(rng, language=lang), items, company(rng))

  for lang in ("sv", "en"):
    items = [item(rng, 25) for _ in range(2)]
    inv = invoice_for(items, rng, credited_invoice_id="00000000-0000-4000-8000-00000000a000", status="sent")
    for key in ("subtotal", "vat_amount", "total"):
      inv[key] = -float(inv[key])  # type: ignore[arg-type]
    add(inv, customer(rng, language=lang), items, company(rng), originalInvoiceNumber="1042")

  for lang in ("sv", "en"):
    items = [item(rng, 25) for _ in range(2)]
    inv = invoice_for(items, rng, currency="EUR", exchange_rate=11.4321, vat_amount_sek=1234.56, total_sek=6172.8, qr_mode=None)
    add(inv, customer(rng, language=lang, country=rng.choice(["DE", "NO", "SE"])), items, company(rng))

  # ROT / RUT and grön teknik.
  for kind in ("rot", "rut", "gron_teknik"):
    work = {"rot": "BYGG", "rut": "STADNING", "gron_teknik": "INSTALLATION_SOLCELLER"}[kind]
    items = [
      item(rng, 25, deduction_type=kind, work_type=work, deduction_amount=1500.0, housing_designation="Stockholm Sicklaön 1:2" if kind != "rut" else None),
      item(rng, 25),
    ]
    if kind == "gron_teknik":
      items.append(item(rng, 25, deduction_type=kind, work_type="INSTALLATION_LADDPUNKT", deduction_amount=900.0))
    inv = invoice_for(items, rng, deduction_total=2400.0 if kind == "gron_teknik" else 1500.0, deduction_personnummer_masked="19800101-XXXX")
    add(inv, customer(rng, customer_type="individual"), items, company(rng))

  # Notices: not VAT registered, reverse charge, export, exempt.
  for over_inv, over_comp in (
    ({"vat_treatment": "exempt"}, {}),
    ({"reverse_charge_text": "Omvänd betalningsskyldighet, artikel 196 i Mervärdesskattedirektivet"}, {}),
    ({"reverse_charge_text": "Omsättning utanför EU, ML 10 kap."}, {}),
    ({}, {"vat_registered": False}),
  ):
    items = [item(rng, 0 if over_comp or over_inv else 25) for _ in range(2)]
    inv = invoice_for(items, rng, **over_inv)
    add(inv, customer(rng), items, company(rng, **over_comp))

  # Long invoices over several pages, with a long note.
  for n in (25, 60):
    items = [item(rng, rng.choice([25, 12])) for _ in range(n)]
    inv = invoice_for(items, rng, notes="\n\n".join(" ".join(rng.choice(WORDS) for _ in range(40)) for _ in range(4)))
    add(inv, customer(rng), items, company(rng))

  return out


QR_CHARS = 'abcdefghijklmnopqrstuvwxyzABC0123456789 {}":,.-\\'


def qr_symbol_cases(rng: random.Random) -> list[list[object]]:
  out: list[list[object]] = [["x"], ["Företag AB"], ["a" * 2000], ["b" * 2400]]
  for _ in range(400):
    n = 1 + rng.randrange(300)
    out.append(["".join(rng.choice(QR_CHARS) for _ in range(n))])
  return out


def qr_resolve_cases(rng: random.Random) -> list[list[object]]:
  out: list[list[object]] = []
  for _ in range(1500):
    total = rng.choice([0, 100, 1234.56, 99.5, 5000.25, -10])
    invoice = {
      "status": rng.choice(["draft", "sent", "overdue", "partially_paid", "paid", "cancelled", "credited", None]),
      "document_type": rng.choice(["invoice", "invoice", "invoice", "proforma", "quote", "delivery_note", None]),
      "credited_invoice_id": rng.choice([None, None, None, "x"]),
      "currency": rng.choice(["SEK", "SEK", "SEK", "EUR", None]),
      "total": total,
      "ore_rounding": rng.choice([None, True, False]),
      "deduction_total": rng.choice([None, 0, 50, 5000]),
      "paid_amount": rng.choice([None, 0, 50]),
      "remaining_amount": rng.choice([None, 0, 10.5, 2000]),
      "qr_mode": rng.choice([None, "", "auto", "bank_app", "swish", "payment_link", "none", "bogus"]),
      "invoice_number": rng.choice([None, "", "  ", "1042", "F-2026-7"]),
      "invoice_date": rng.choice([None, "2026-07-21", "nope"]),
      "due_date": rng.choice([None, "2026-08-20", "2026-08-20T00:00:00Z"]),
      "payment_link_url": rng.choice([None, "", " https://pay.example.com/x ", "https://pay.example.com/abc"]),
    }
    company = {
      "company_name": rng.choice([None, "", "Företag AB", "Ö\u00e9 \"Co\""]),
      "org_number": rng.choice([None, "", "5560360793", "556036-0793"]),
      "bankgiro": rng.choice([None, "", "5050-1055", "123-4567", "1234567", " 5050-1055 "]),
      "plusgiro": rng.choice([None, "", "4 89 52-7", "12345", "4895-27"]),
      "invoice_show_bankgiro": rng.choice([None, True, False]),
      "invoice_show_plusgiro": rng.choice([None, True, False]),
      "invoice_show_ocr": rng.choice([None, True, False]),
      "invoice_qr_mode": rng.choice([None, "auto", "swish", "bank_app", "none", "x"]),
      "swish": rng.choice([None, "", "1231181189", "070-123 45 67", "12345"]),
      "invoice_show_swish": rng.choice([None, True, False]),
      "ore_rounding": rng.choice([None, True, False]),
    }
    customer = rng.choice(
      [
        None,
        {"customer_type": "individual", "country": None},
        {"customer_type": "company", "country": "SE"},
        {"customer_type": "individual", "country": "Sverige"},
        {"customer_type": "company", "country": "NO"},
        {"country": "Tyskland"},
      ]
    )
    out.append([{"invoice": invoice, "company": company, "customer": customer, "lang": rng.choice(["sv", "en"])}])
  return out


def filename_cases(rng: random.Random) -> list[list[object]]:
  names = [None, "", "Oppy", "Kund ÅÄÖ AB", "  spaced  name. ", 'a<b>c:d"e/f\\g|h?i*j', "x" * 300, "é" * 200, "\ud83d\ude00" * 70, "dots...", "tab\tnew\nline"]
  numbers = [None, "", "2621", "F 2026/7", "  ", "a" * 60]
  out: list[list[object]] = []
  for _ in range(600):
    out.append(
      [
        {
          "companyName": rng.choice(names),
          "customerName": rng.choice(names),
          "invoiceNumber": rng.choice(numbers),
          "invoiceId": rng.choice([None, "6f1c2a3e-0000-4000-8000-000000000001", ""]),
          "invoiceDate": rng.choice([None, "", "2026-07-21", "2026-07-21T10:00:00Z"]),
          "documentType": rng.choice([None, "invoice", "proforma", "quote", "delivery_note"]),
          "isCreditNote": rng.choice([False, True]),
        }
      ]
    )
  return out


def text_fit_cases(rng: random.Random) -> list[list[object]]:
  words = WORDS + [
    "https://example.com/a/very/long/path?with=query&and=more",
    "a" * 80,
    "iiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiii",
    "Ж" * 30,
    "kund@example.se",
  ]
  out: list[list[object]] = []
  for _ in range(400):
    parts = []
    for _ in range(rng.randint(0, 30)):
      parts.append(rng.choice(words))
      parts.append(rng.choice([" ", " ", "\n", "\n\n", "\n \n", "\t", "  "]))
    out.append(["".join(parts)])
  return out


def amount_cases(rng: random.Random) -> list[list[object]]:
  out: list[list[object]] = [[0, "sv"], [{"$num": "-0"}, "sv"], [-0.004, "sv"], [-1234.5, "sv"], [1e21, "en"], [-1234.5, "en"], [0.005, "sv"], [1.005, "sv"]]
  for _ in range(600):
    out.append([round(rng.uniform(-1e7, 1e7), rng.choice([0, 1, 2, 3])), rng.choice(["sv", "en"])])
  return out


def record(module: str, export: str, cases_: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases_]}))
  # server-only and react-pdf's one instance are resolved by the hooks (react-pdf needs React's client build).
  env = {**os.environ, "NODE_OPTIONS": f"{os.environ.get('NODE_OPTIONS', '')} --import {PDF_HOOKS.as_uri()}".strip()}
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env=env)


def main() -> None:
  rng = random.Random(SEED + 1)
  with tempfile.TemporaryDirectory() as tmp_name:
    tmp = Path(tmp_name)
    record("parity:invoicing_pdf_oracle.ts", "renderInvoicePdfCase", [[case] for case in cases()], OUT, tmp)
    out_dir = OUT.parent
    record("src/lib/invoices/bank-payment-qr.ts", "bankPaymentQrSymbol", qr_symbol_cases(rng), out_dir / "bank_payment_qr_symbol.expected.json.gz", tmp)
    record("src/lib/invoices/payment-qr.ts", "resolveInvoicePaymentQr", qr_resolve_cases(rng), out_dir / "resolve_invoice_payment_qr.expected.json.gz", tmp)
    record("src/lib/invoices/pdf-filename.ts", "invoicePdfFilename", filename_cases(rng), out_dir / "invoice_pdf_filename.expected.json.gz", tmp)
    record(
      "src/lib/invoices/pdf-filename.ts",
      "paymentConfirmationPdfFilename",
      [[n] for n in (None, "", "2621", "F 2026 / 7", "  a  b  ", "x" * 60, "Ö\u0000k")],
      out_dir / "payment_confirmation_pdf_filename.expected.json.gz",
      tmp,
    )
    record("parity:invoicing_pdf_oracle.ts", "textFit", text_fit_cases(rng), out_dir / "pdf_text_fit.expected.json.gz", tmp)
    record("src/lib/invoices/pdf/format.ts", "formatPdfAmount", amount_cases(rng), out_dir / "format_pdf_amount.expected.json.gz", tmp)


if __name__ == "__main__":
  main()
