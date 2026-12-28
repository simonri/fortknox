"""Port of src/lib/invoices/__tests__/voucher-open-invoice-warning.test.ts over the real database."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.voucher_open_invoice_warning import open_invoice_voucher_warning
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def line(account: str, debit: Any, credit: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


async def warn(session: AsyncSession, company: UUID, *lines: dict[str, Any], **entry: Any) -> dict[str, Any] | None:
  return await open_invoice_voucher_warning(session, company, {"entry_date": "2026-11-01", "lines": lines, **entry})


async def owed(session: AsyncSession, company: UUID, user: User, remaining: Any = 12500, number: str | None = "1042", **columns: Any) -> UUID:
  return await insert_invoice(session, company, user.id, **{"status": "sent", "invoice_number": number, "remaining_amount": Decimal(str(remaining)), **columns})


@contextmanager
def statements(session: AsyncSession) -> Iterator[list[str]]:
  seen: list[str] = []

  def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    seen.append(statement)

  engine = session.get_bind()
  event.listen(engine, "before_cursor_execute", record)
  try:
    yield seen
  finally:
    event.remove(engine, "before_cursor_execute", record)


async def test_asks_nothing_of_the_database_for_a_verifikat_that_settles_neither_control_account(session: AsyncSession, company: UUID) -> None:
  with statements(session) as seen:
    assert await warn(session, company, line("5410", 1000, 0), line("1930", 0, 1000), line("1510", 500, 0), line("3001", 0, 500)) is None
  assert seen == []


async def test_warns_when_the_credit_on_kundfordringar_is_exactly_what_an_owed_invoice_has_left(session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await owed(session, company, user)
  assert await warn(session, company, line("1930", 12500, 0), line("1510", 0, 12500)) == {
    "code": "OPEN_INVOICE_COVERS_POSTING",
    "message_sv": "Verifikationen bokar 12\u00a0500\u00a0kr mot konto 1510, precis vad kundfaktura 1042 har kvar att betala. "
    + "Matcha betalningen mot fakturan i stället: annars står fakturan kvar som obetald i reskontran.",
    "message_en": "The verifikat posts 12\u00a0500\u00a0kr to account 1510, exactly what customer invoice 1042 has left to pay. "
    + "Match the payment to the invoice instead: otherwise the invoice stays open in the ledger of open invoices.",
    "details": {"account_number": "1510", "amount": 12500, "invoices": [{"kind": "customer", "id": str(invoice)}]},
  }


async def test_names_several_invoices_at_most_three(session: AsyncSession, company: UUID, user: User) -> None:
  for number in ("1", "2", "3", "4"):
    await owed(session, company, user, 300, number)
  warning = await warn(session, company, line("1510", 0, "400.00"), line("1510", 100, 0))
  assert warning is not None
  assert len(warning["details"]["invoices"]) == 3
  assert "kundfakturorna " in warning["message_sv"]
  assert " var för sig har kvar att betala." in warning["message_sv"]
  assert " each have left to pay." in warning["message_en"]


async def test_warns_when_the_debit_on_leverantorsskulder_is_exactly_what_an_open_supplier_invoice_has_left(
  session: AsyncSession, company: UUID, user: User
) -> None:
  invoice = await insert_supplier_invoice(session, company, user.id, total=800.5, supplier_invoice_number="F-77")
  lines = line("2440", 800.5, 0), line("1930", 0, 800.5)
  warning = await warn(session, company, *lines)
  assert warning is not None
  assert (warning["code"], warning["details"]) == (
    "OPEN_INVOICE_COVERS_POSTING",
    {"account_number": "2440", "amount": Decimal("800.5"), "invoices": [{"kind": "supplier", "id": str(invoice)}]},
  )
  assert "leverantörsfaktura F-77 har kvar att betala" in warning["message_sv"]
  assert "supplier invoice F-77 has left to pay" in warning["message_en"]


async def test_leaves_a_reversed_or_settled_supplier_invoice_alone(session: AsyncSession, company: UUID, user: User) -> None:
  await insert_supplier_invoice(session, company, user.id, total=800, status="disputed")
  await insert_supplier_invoice(session, company, user.id, total=800, supplier_invoice_number="LF-101", reversed_at=datetime(2026, 10, 1, tzinfo=UTC))
  assert await warn(session, company, line("2440", 800, 0), line("1930", 0, 800)) is None


async def test_stays_silent_when_no_owed_invoice_has_that_amount_left_and_for_an_invoice_in_another_currency(
  session: AsyncSession, company: UUID, user: User
) -> None:
  lines = line("1930", 300, 0), line("1510", 0, 300)
  await owed(session, company, user, 301)
  await owed(session, company, user, 300, None, status="draft")
  await owed(session, company, user, 300, "8", document_type="proforma")
  assert await warn(session, company, *lines) is None
  await owed(session, company, user, 300, "7", currency="EUR")
  assert await warn(session, company, *lines) is None
  await owed(session, company, user, 300, "9", status="overdue")
  assert await warn(session, uuid4(), *lines) is None
  assert await warn(session, company, *lines) is not None


async def test_leaves_a_rattelse_and_an_ingaende_balans_alone(session: AsyncSession, company: UUID, user: User) -> None:
  await owed(session, company, user)
  lines = line("1930", 12500, 0), line("1510", 0, 12500)
  with statements(session) as seen:
    assert await warn(session, company, *lines, entry_date="", replaces={"entry_date": "2026-10-01", "lines": lines}) is None
    assert await warn(session, company, *lines, entry_date="2026-01-01", opening_balance=True) is None
  assert seen == []


async def test_raises_when_the_read_fails_for_the_guard_to_pass_over(session: AsyncSession) -> None:
  with pytest.raises(Exception, match="uuid"):
    await open_invoice_voucher_warning(session, "not-a-company", {"entry_date": "2026-11-01", "lines": [line("1510", 0, 300)]})
