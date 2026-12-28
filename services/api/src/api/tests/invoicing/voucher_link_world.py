"""A customer invoice and a posted verifikat to link to it, judged by the pre-stage validator and by
link_invoice_to_voucher: the two halves of api.invoices.voucher_matching must give the same answer."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID

from api.invoices.voucher_matching import ValidateResult, link_invoice_to_voucher_rpc, validate_voucher_for_invoice_link
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice, invoice_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_NUMBER = count(1)

type VoucherLines = list[tuple[str, Any, Any]]


@dataclass
class LinkWorld:
  session: AsyncSession
  company: UUID
  user: User

  async def invoice(self, total: float, **columns: Any) -> dict[str, Any]:
    amount = Decimal(str(total))
    values = {
      "invoice_number": f"F-{next(_NUMBER)}",
      "subtotal": amount,
      "vat_amount": 0,
      "total": amount,
      "paid_amount": 0,
      "remaining_amount": amount,
      "due_date": date(2026, 5, 1),
      **columns,
    }
    return await invoice_row(self.session, await insert_invoice(self.session, self.company, self.user.id, status="sent", **values))

  async def payment_row(self, invoice_id: Any, entry: UUID, amount: float, currency: str = "SEK") -> None:
    """A payment row that already points at the verifikat."""
    await self.session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :i, '2026-05-01', :a, :cur, :je)
      """),
      {"u": self.user.id, "c": self.company, "i": invoice_id, "a": Decimal(str(amount)), "cur": currency, "je": entry},
    )

  async def used_by_others(self, entry: UUID, amounts: Sequence[float], currency: str = "SEK") -> None:
    for amount in amounts:
      other = await self.invoice(amount)
      await self.payment_row(other["id"], entry, amount, currency)

  async def judge(self, invoice: dict[str, Any], entry: UUID, amount: float | None = None) -> ValidateResult:
    """The validator's answer, after checking that the RPC gives the same one (its writes are rolled back)."""
    result = await validate_voucher_for_invoice_link(self.session, self.company, invoice, str(entry), amount)
    savepoint = await self.session.begin_nested()
    try:
      linked = await link_invoice_to_voucher_rpc(self.session, invoice["id"], entry, self.user.id, self.company, None, amount)
    finally:
      await savepoint.rollback()
    assert linked["ok"] is result.ok, (linked, result)
    if result.ok:
      assert _plain(linked, "payment_amount", "remaining_amount", "voucher_remaining") == [
        result.payment_amount,
        result.remaining_after,
        result.voucher_remaining_after,
      ]
    else:
      assert linked["code"] == result.code
      assert {k: _number(v) for k, v in linked.get("details", {}).items()} == (result.details or {})
    return result


def _number(value: Any) -> Any:
  return float(value) if isinstance(value, Decimal) else value


def _plain(answer: dict[str, Any], *keys: str) -> list[Any]:
  return [_number(answer[key]) for key in keys]


def refusal(result: ValidateResult) -> tuple[bool, str | None, dict[str, Any] | None]:
  return result.ok, result.code, result.details


def settlement(result: ValidateResult) -> tuple[bool, float, float, bool, float]:
  return result.ok, result.payment_amount, result.remaining_after, result.is_fully_paid, result.voucher_remaining_after
