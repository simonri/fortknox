"""Port of src/lib/invoices/editor/__tests__/voucher-preview-matches-booking.test.ts (2), its API half (#114): the
editor's send confirm previews the verifikat the send books, row for row. The editor's bodies are the web port's:
apps/web/src/lib/invoices/editor/voucher-preview-matches-booking.test.ts pins them as
voucher-preview-matches-booking.bodies.json. The write body goes through the schema, the write path and the builder the
send books with; the preview body through propose_draft_send_lines, as POST /invoices/editor/voucher-preview passes it.

As in the TS, the fiscal period lookup and the month check are faked: the voucher is the subject here.
"""

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, invoice_entries
from api.common.api_schemas.invoices import CreateInvoiceSchema
from api.common.zod import safe_parse, zod_output
from api.invoices.build_invoice_write import build_invoice_write_data
from api.invoices.editor_voucher_preview import propose_draft_send_lines
from api.models.user import User
from api.money import round_ore_double, to_double
from api.tests.invoicing.conftest import upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BODIES: dict[str, Any] = json.loads(
  (Path(__file__).resolve().parents[6] / "apps/web/src/lib/invoices/editor/voucher-preview-matches-booking.bodies.json").read_text(encoding="utf-8")
)

type Row = tuple[str, float, float, dict[str, str] | None]


@pytest.fixture(autouse=True)
def _voucher_only(monkeypatch: pytest.MonkeyPatch) -> None:
  async def find_fiscal_period(*_args: Any, **_kwargs: Any) -> str:
    return "period-1"

  async def bookable(*_args: Any, **_kwargs: Any) -> None:
    return None

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(invoice_entries, "assert_accrued_income_lines_bookable", bookable)


async def booked_rows(session: AsyncSession, company: UUID, user: User, body: dict[str, Any]) -> list[Row]:
  """The verifikat the send books for the write body."""
  await upsert_settings(session, company, user.id, vat_registered=True, accounting_method="accrual")
  await session.execute(
    text(
      """INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_class, account_group, account_type, normal_balance)
         VALUES (:c, :u, '3041', 'Försäljning av tjänster', 3, '30', 'revenue', 'credit') ON CONFLICT DO NOTHING"""
    ),
    {"c": company, "u": user.id},
  )
  parsed = safe_parse(CreateInvoiceSchema, body)
  assert parsed.success is True, parsed
  built = await build_invoice_write_data(
    session,
    company_id=company,
    customer={
      "id": body["customer_id"],
      "customer_type": "swedish_business",
      "vat_number": "SE556677889901",
      "vat_number_validated": True,
      "personal_number": None,
      "country": "SE",
    },
    document_type="invoice",
    input_=zod_output(parsed.data),
  )
  assert built.ok, (built.code, built.details, built.db_error)
  invoice = {
    **built.invoice_fields,
    "id": "invoice-1",
    "invoice_number": "1043",
    "items": [{**row, "id": f"item-{i}", "invoice_id": "invoice-1"} for i, row in enumerate(built.items)],
  }
  entry = await invoice_entries.build_invoice_journal_entry_input(session, company, invoice, "aktiebolag")
  assert entry is not None
  rows: list[Row] = [
    (
      line["account_number"],
      round_ore_double(to_double(line.get("debit_amount") or 0)),
      round_ore_double(to_double(line.get("credit_amount") or 0)),
      line.get("dimensions") or None,
    )
    for line in entry["lines"]
  ]
  return [row for row in rows if row[1] != 0 or row[2] != 0]


def preview_rows(body: dict[str, Any]) -> list[Row]:
  """The verifikat the editor's confirm shows for the same rows."""
  return [
    (line["account_number"], float(line["debit_amount"] or 0), float(line["credit_amount"] or 0), line.get("dimensions"))
    for line in propose_draft_send_lines(body)
  ]


class TestTheEditorConfirmPreviewsTheVerifikatTheSendBooks:
  async def test_the_reported_f005_september_on_an_october_invoice_credits_1790(self, session: AsyncSession, company: UUID, user: User) -> None:
    bodies = BODIES["reported_f005"]
    booked = await booked_rows(session, company, user, bodies["write"])
    assert booked == [("1510", 125000, 0, None), ("1790", 0, 100000, None), ("2611", 0, 25000, None)]
    assert preview_rows(bodies["preview"]) == booked

  async def test_a_29xx_a_17xx_an_own_account_a_dimension_bag_and_a_plain_row_on_one_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    bodies = BODIES["mixed"]
    booked = await booked_rows(session, company, user, bodies["write"])
    assert [row[0] for row in booked] == ["1510", "2970", "1790", "3041", "3001", "2611", "3002", "2621"]
    assert preview_rows(bodies["preview"]) == booked
