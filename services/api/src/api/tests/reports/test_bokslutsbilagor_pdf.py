"""Port of src/lib/reports/__tests__/bokslutsbilagor-pdf-template.test.ts. The words of the document are held to Accounted's in
tests/parity/reports/test_parity_bokslutsbilagor.py."""

from decimal import Decimal
from typing import Any

import pypdfium2
import pytest
from api.reports.bokslutsbilagor import bokslutsbilagor_pdf_context, render_bokslutsbilagor_pdf

pytestmark = pytest.mark.asyncio


def account(n: int) -> dict[str, Any]:
  stated = Decimal(-95_000 - n)
  return {
    "account_key": f"manual:{2300 + n}",
    "kind": "manual",
    "account_number": str(2300 + n),
    "name": f"Skuld {n} med ett ganska långt namn för radbrytning",
    "opening_balance": Decimal(-100_000 - n),
    "movement": Decimal(5000),
    "closing_balance": stated,
    "external_label_sv": "Saldo enligt underlag (angivet vid signering)",
    "external_label_en": "Balance per supporting documents (stated at sign-off)",
    "external_balance": stated,
    "difference": Decimal(0),
    "signoff": {
      "id": f"s{n}",
      "through_date": "2026-12-31",
      "on_balansdag": n % 2 == 0,
      "external_balance": stated,
      "ledger_balance": stated,
      "unexplained_difference": Decimal(0),
      "note": "Enligt engagemangsbesked → kontrollerat" if n % 3 == 0 else None,
      "signed_by": "u1",
      "signed_by_label": "yasemin@example.se",
      "signed_at": "2027-01-10T08:00:00Z",
    },
    "attachments": [
      {
        "id": f"a{n}",
        "through_date": "2026-12-31",
        "file_name": f"engagemangsbesked-{n}.pdf",
        "mime_type": "application/pdf",
        "size_bytes": 1234,
        "sha256": "ab" * 32,
        "note": None,
        "uploaded_by_label": "yasemin@example.se",
        "uploaded_at": "2027-01-09T08:00:00Z",
        "removed_at": "2027-01-09T09:00:00Z" if n == 1 else None,
        "removed_reason": "fel fil" if n == 1 else None,
      }
    ],
  }


def report(accounts: list[dict[str, Any]], summary: dict[str, int]) -> dict[str, Any]:
  by = "yasemin@example.se"
  done = {"key": "bank_signed", "group": "avstamning", "label_sv": "Bankkonton avstämda", "label_en": "Bank reconciled", "state": "done"}
  skipped = {"key": "inventory_valued", "group": "vardering", "label_sv": "Varulager inventerat", "label_en": "Inventory counted", "state": "not_applicable"}
  return {
    "company": {"name": "Exempel Redovisning AB", "org_number": "5577889909"},
    "period": {"id": "fy-2026", "name": "Räkenskapsår 2026", "start": "2026-01-01", "end": "2026-12-31"},
    "generated_at": "2027-01-15T10:00:00Z",
    "app_version": "1.2.3",
    "checklist": {
      "items": [
        {**done, "done_at": None, "done_by_label": None, "note": None},
        {**skipped, "done_at": "2027-01-06T08:00:00Z", "done_by_label": by, "note": "Inget lager"},
      ],
      "summary": {"total": 2, "done": 1, "not_applicable": 1, "open": 0},
    },
    "accounts": accounts,
    "summary": {**dict.fromkeys(("accounts", "signed_on_balansdag", "signed_other_date", "unsigned", "attachments"), 0), **summary},
  }


async def printed(document: dict[str, Any]) -> list[str]:
  """The text of each page, every run of space-like characters one space."""
  body = await render_bokslutsbilagor_pdf(document)
  assert body.startswith(b"%PDF-")
  return [" ".join(page.get_textpage().get_text_range().split()) for page in pypdfium2.PdfDocument(body)]


class TestBokslutsbilagorPdf:
  async def test_renders_a_multi_page_parm_with_winansi_safe_text(self) -> None:
    summary = {"accounts": 40, "signed_on_balansdag": 20, "signed_other_date": 20, "attachments": 39}
    pages = await printed(report([account(n) for n in range(40)], summary))
    assert len(pages) > 1
    for number, page in enumerate(pages, 1):
      assert "Org.nr: 557788-9909" in page
      assert f"Sida {number} av {len(pages)}" in page
    text = " ".join(pages)
    assert [n for n in range(40) if f"{2300 + n} Skuld {n} med" not in text] == []
    assert "Enligt engagemangsbesked -> kontrollerat" in text
    assert "→" not in text
    assert "40 · signerade per balansdagen 20 · annan dag 20 · osignerade 0" in text
    assert "[-] Ej tillämpl. Varulager inventerat (Inget lager) yasemin@example.se 2027-01-06 09:00:00" in text
    assert "Borttagen: engagemangsbesked-1.pdf (fel fil)" in text

  async def test_renders_the_empty_parm(self) -> None:
    [page] = await printed(report([], {}))
    assert "Inga balanskonton med saldo eller rörelse i perioden." in page

  async def test_prints_every_free_text_with_plain_spaces_and_ascii_signs(self) -> None:
    raw, plain = "A\u00a0B\u202fC\u2009D→E−F", "A B C D->E-F"
    active, removed = account(0), account(1)
    for row in (active, removed):
      row["name"] = row["external_label_sv"] = row["signoff"]["note"] = row["signoff"]["signed_by_label"] = raw
      row["attachments"][0]["file_name"] = raw
    active["attachments"][0]["note"] = removed["attachments"][0]["removed_reason"] = raw
    document = report([active, removed], {})
    document["company"]["name"] = raw
    document["checklist"]["items"][1].update(label_sv=raw, note=raw, done_by_label=raw)

    context = bokslutsbilagor_pdf_context(document)
    assert context["company"]["name"] == plain
    [item] = context["groups"]["Värdering"]
    assert (item["label"], item["who"]) == (f"{plain} ({plain})", f"{plain} 2027-01-06 09:00:00")
    for row in context["accounts"]:
      assert (row["name"], row["external_label_sv"]) == (plain, plain)
      assert f" av {plain} (" in row["signoff"]
      assert row["signoff"].endswith(f": {plain}")
    assert [row["files"][0]["name"] for row in context["accounts"]] == [f"{plain} ({plain})", f"Borttagen: {plain} ({plain})"]

    pdf = pypdfium2.PdfDocument(await render_bokslutsbilagor_pdf(document))
    text = "".join(page.get_textpage().get_text_range() for page in pdf)
    assert plain in text
    assert [char for char in "\u202f\u2009→−" if char in text] == []

  async def test_carries_accounteds_document_metadata(self) -> None:
    document = report([], {})
    document["company"]["name"] = "Pil → AB"
    metadata = pypdfium2.PdfDocument(await render_bokslutsbilagor_pdf(document)).get_metadata_dict()
    assert metadata["Title"] == "Bokslutsbilagor Räkenskapsår 2026"
    assert metadata["Author"] == "Pil → AB"
    assert metadata["Subject"] == "Bokslutsbilagor per balansdagen"
