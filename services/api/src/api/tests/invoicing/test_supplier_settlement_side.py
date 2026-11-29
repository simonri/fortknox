"""Port of src/lib/invoices/__tests__/supplier-settlement-side.test.ts (1 case plus one it.each of 3 rows):
resolve_supplier_settlement_side asks purchasing's supplier_invoice_settlement_side function and falls back to the 244x
debit. The function is replaced by what the TS queued as its answer; a failing call is a statement the database
refuses."""

from typing import Any

import pytest
from api.invoices.supplier_settlement_side import AP_DEBIT_SIDE, SupplierSettlementSide, resolve_supplier_settlement_side
from api.supplier_invoices import service as supplier_invoices_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def answer(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, *, fail: bool = False) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []

  async def settlement_side(session: AsyncSession, supplier_invoice_id: Any, company_id: Any) -> dict[str, Any] | None:
    calls.append((supplier_invoice_id, company_id))
    if fail:
      await session.execute(text("SELECT supplier_invoice_settlement_side_missing()"))  # function does not exist
    return row

  monkeypatch.setattr(supplier_invoices_service, "supplier_invoice_settlement_side", settlement_side)
  return calls


async def test_asks_the_database_function_by_invoice_id_and_returns_what_it_says(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  calls = answer(monkeypatch, {"settlement_side": "bank_credit", "account_prefix": "19", "entry_side": "credit"})
  side = await resolve_supplier_settlement_side(session, "company-1", "si-1")
  assert side == SupplierSettlementSide(side="bank_credit", account_prefix="19", entry_side="credit")
  assert calls == [("si-1", "company-1")]


# Falling back to the 244x debit is the behaviour every invoice had before the function existed: a deploy that reaches
# the app before the migration, or a transient read failure, must never widen the search to 19xx on a guess.
@pytest.mark.parametrize(
  ("row", "fail"),
  [
    pytest.param(None, True, id="the call fails"),
    pytest.param(None, False, id="the invoice is not visible (no row)"),
    pytest.param({"settlement_side": "x", "account_prefix": "30", "entry_side": "credit"}, False, id="the answer is not one of the two sides"),
  ],
)
async def test_falls_back_to_the_244x_debit(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, fail: bool) -> None:
  answer(monkeypatch, row, fail=fail)
  assert await resolve_supplier_settlement_side(session, "company-1", "si-1") == AP_DEBIT_SIDE
