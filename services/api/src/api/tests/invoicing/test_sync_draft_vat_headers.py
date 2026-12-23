"""src/lib/invoices/__tests__/sync-draft-vat-headers.test.ts (invoicing.api.13): deriveInvoiceVatHeader and
syncDraftVatHeadersForCustomer. The TS queued Supabase answers; here the customer, the drafts and the settings are
rows, and the assertions read the invoices back."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.sync_draft_vat_headers import sync_draft_vat_headers_for_customer
from api.invoices.vat_rules import (
  EU_GOODS_SUPPLY_NOTICE,
  EU_REVERSE_CHARGE_NOTICE,
  EXPORT_GOODS_NOTICE_SV,
  EXPORT_SERVICES_NOTICE_SV,
  derive_invoice_vat_header,
  get_vat_rules,
)
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row, refuse, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

VALIDATED_FR: dict[str, Any] = {"customer_type": "eu_business", "vat_number_validated": True, "country": "FR"}
UNVALIDATED_FR: dict[str, Any] = {**VALIDATED_FR, "vat_number_validated": False}

HEADER_COLUMNS = ("vat_treatment", "moms_ruta", "reverse_charge_text", "vat_treatment_override", "delivery_country")


def derive(customer: dict[str, Any], line_rates: list[float], *, vat_registered: bool) -> dict[str, str | None]:
  return derive_invoice_vat_header(
    get_vat_rules(customer["customer_type"], customer.get("vat_number_validated", False), customer["country"]), line_rates, vat_registered=vat_registered
  )


class TestDeriveInvoiceVatHeader:
  def test_reverse_charge_for_a_validated_eu_business_with_a_0_line(self) -> None:
    assert derive(VALIDATED_FR, [0], vat_registered=True) == {
      "vat_treatment": "reverse_charge",
      "moms_ruta": "39",
      "reverse_charge_text": EU_REVERSE_CHARGE_NOTICE,
    }

  def test_swedish_vat_while_the_number_is_not_validated(self) -> None:
    assert derive(UNVALIDATED_FR, [0], vat_registered=True) == {"vat_treatment": "standard_25", "moms_ruta": "05", "reverse_charge_text": None}

  def test_no_reverse_charge_notice_when_only_swedish_rates_are_charged(self) -> None:
    assert derive(VALIDATED_FR, [12], vat_registered=True)["vat_treatment"] == "standard_25"

  def test_keeps_the_notice_on_a_mixed_invoice_and_on_a_text_only_document(self) -> None:
    assert derive(VALIDATED_FR, [0, 12], vat_registered=True)["vat_treatment"] == "reverse_charge"
    assert derive(VALIDATED_FR, [], vat_registered=True)["vat_treatment"] == "reverse_charge"

  def test_export_for_a_non_eu_business(self) -> None:
    assert derive({"customer_type": "non_eu_business", "country": "US"}, [0], vat_registered=True) == {
      "vat_treatment": "export",
      "moms_ruta": "40",
      "reverse_charge_text": EXPORT_SERVICES_NOTICE_SV,
    }

  def test_momsfri_for_a_seller_that_is_not_vat_registered(self) -> None:
    assert derive(VALIDATED_FR, [0], vat_registered=False) == {"vat_treatment": "exempt", "moms_ruta": None, "reverse_charge_text": None}


async def add_item(session: AsyncSession, invoice_id: UUID, *, vat_rate: float = 25, line_type: str = "product") -> None:
  await session.execute(
    text("""
      INSERT INTO invoice_items (id, invoice_id, description, quantity, unit_price, line_total, vat_rate, line_type)
      VALUES (:id, :i, 'Rad', 1, 0, 0, :r, :t)
    """),
    {"id": uuid4(), "i": invoice_id, "r": vat_rate, "t": line_type},
  )


def header(row: dict[str, Any]) -> dict[str, Any]:
  return {column: row[column] for column in HEADER_COLUMNS}


@pytest.mark.asyncio
class TestSyncDraftVatHeadersForCustomer:
  async def customer(self, session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
    return await insert_customer(session, company, user.id, "Client SARL", **{**VALIDATED_FR, **columns})

  async def test_moves_a_stale_25_draft_to_reverse_charge_once_the_customer_is_validated(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, vat_registered=True)
    customer = await self.customer(session, company, user)
    draft = await insert_invoice(session, company, user.id, customer_id=customer, vat_treatment="standard_25", moms_ruta="05")
    await add_item(session, draft, vat_rate=0)
    await add_item(session, draft, line_type="text")
    # Only open drafts of this customer: never a credit note, a self-billed row, an issued invoice or another customer.
    credit = await insert_invoice(session, company, user.id, customer_id=customer, credited_invoice_id=draft, vat_treatment="standard_25", moms_ruta="05")
    self_billed = await insert_invoice(
      session, company, user.id, customer_id=customer, is_self_billed=True, external_invoice_number="SB-1", vat_treatment="standard_25", moms_ruta="05"
    )
    issued = await insert_invoice(
      session, company, user.id, customer_id=customer, status="sent", invoice_number="F-1", vat_treatment="standard_25", moms_ruta="05"
    )
    other = await insert_invoice(session, company, user.id, vat_treatment="standard_25", moms_ruta="05")

    assert await sync_draft_vat_headers_for_customer(session, company, customer) == 1

    assert header(await invoice_row(session, draft)) == {
      "vat_treatment": "reverse_charge",
      "moms_ruta": "39",
      "reverse_charge_text": EU_REVERSE_CHARGE_NOTICE,
      "vat_treatment_override": None,
      "delivery_country": None,
    }
    for untouched in (credit, self_billed, issued, other):
      assert (await invoice_row(session, untouched))["vat_treatment"] == "standard_25"

  async def test_writes_nothing_when_the_header_already_matches(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, vat_registered=True)
    customer = await self.customer(session, company, user)
    draft = await insert_invoice(
      session, company, user.id, customer_id=customer, vat_treatment="reverse_charge", moms_ruta="39", reverse_charge_text=EU_REVERSE_CHARGE_NOTICE
    )
    await add_item(session, draft, vat_rate=0)
    before = (await invoice_row(session, draft))["updated_at"]

    assert await sync_draft_vat_headers_for_customer(session, company, customer) == 0
    assert (await invoice_row(session, draft))["updated_at"] == before

  async def test_leaves_the_lines_alone_a_25_line_keeps_a_swedish_header(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, vat_registered=True)
    customer = await self.customer(session, company, user)
    draft = await insert_invoice(session, company, user.id, customer_id=customer, vat_treatment="standard_25", moms_ruta="05")
    await add_item(session, draft, vat_rate=25)

    assert await sync_draft_vat_headers_for_customer(session, company, customer) == 0
    assert (await session.execute(text("SELECT vat_rate FROM invoice_items WHERE invoice_id = :i"), {"i": draft})).scalar_one() == 25
    assert (await invoice_row(session, draft))["vat_treatment"] == "standard_25"

  async def test_keeps_a_stated_goods_export_whatever_the_customer_turns_into(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, vat_registered=True)
    customer = await self.customer(session, company, user, vat_number="FR12345678901")
    draft = await insert_invoice(
      session,
      company,
      user.id,
      customer_id=customer,
      vat_treatment="export",
      moms_ruta="36",
      reverse_charge_text=EXPORT_GOODS_NOTICE_SV,
      vat_treatment_override="export",
      delivery_country="NO",
    )
    await add_item(session, draft, vat_rate=0)

    # Re-derived from the statement, not from the (reverse-charge) customer: the header already matches.
    assert await sync_draft_vat_headers_for_customer(session, company, customer) == 0
    assert header(await invoice_row(session, draft))["vat_treatment_override"] == "export"

  async def test_falls_back_to_the_customer_and_clears_the_statement_when_the_buyer_vat_number_loses_its_validation(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await upsert_settings(session, company, user.id, vat_registered=True)
    customer = await self.customer(session, company, user, vat_number="FR12345678901", vat_number_validated=False)
    draft = await insert_invoice(
      session,
      company,
      user.id,
      customer_id=customer,
      vat_treatment="reverse_charge",
      moms_ruta="35",
      reverse_charge_text=EU_GOODS_SUPPLY_NOTICE,
      vat_treatment_override="reverse_charge",
      delivery_country="FR",
    )
    await add_item(session, draft, vat_rate=0)

    assert await sync_draft_vat_headers_for_customer(session, company, customer) == 1
    # Never 0 % the facts no longer support, and no delivery_country left behind to route revenue to 3108.
    assert header(await invoice_row(session, draft)) == {
      "vat_treatment": "standard_25",
      "moms_ruta": "05",
      "reverse_charge_text": None,
      "vat_treatment_override": None,
      "delivery_country": None,
    }

  async def test_does_nothing_for_an_unknown_customer(self, session: AsyncSession, company: UUID) -> None:
    assert await sync_draft_vat_headers_for_customer(session, company, uuid4()) == 0

  async def test_never_throws_a_failing_read_reports_zero(self, company: UUID) -> None:
    class Broken:
      def begin_nested(self) -> Any:
        raise RuntimeError("boom")

    assert await sync_draft_vat_headers_for_customer(Broken(), company, uuid4()) == 0  # type: ignore[arg-type]

  async def test_a_refused_write_reports_zero_and_leaves_the_transaction_usable(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Port-only: the sync runs inside the customer route's transaction, which must still commit after a refusal.
    await upsert_settings(session, company, user.id, vat_registered=True)
    customer = await self.customer(session, company, user)
    draft = await insert_invoice(session, company, user.id, customer_id=customer, vat_treatment="standard_25", moms_ruta="05")
    await add_item(session, draft, vat_rate=0)

    async with refuse(session, "invoices", "UPDATE"):
      assert await sync_draft_vat_headers_for_customer(session, company, customer) == 0
      assert (await invoice_row(session, draft))["vat_treatment"] == "standard_25"
