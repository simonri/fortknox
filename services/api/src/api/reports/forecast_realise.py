"""Actuals replace forecasts (port of src/lib/forecast/realise.ts): when bank rows arrive, an open forecast row one of them pays is marked
realised and points at it.

Why it matters: the projection starts from the bank balance. A payment that lands before its row's date is in that balance already, and
the open row would count it a second time until its date passed. Rows dated before today leave the projection anyway; realising them also
tells the API and the page that the money came.

Decided by Arkiv's rule, find_match (api.arkiv.agreements.observe), so "is this bank row that expected payment" has one answer in the
product: the same amount to the öre, in SEK, within DATE_TOLERANCE_DAYS of the expected date, the sign the row's direction asks for. A name
in the bank text that the row's note or outside system carries proves it; one amount hit with no name is taken when it is the only one; two
hits are nobody's. Rows are tried earliest first, and a bank row that realised one row is never used for another.

Only observes: nothing is booked, linked or attached, and no journal table is read or written. A row linked to an invoice is left alone: the
invoice counts in its place and its own match settles it. Idempotent: the update is compare-and-set on open, so running the same arrival
twice changes nothing."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy import ARRAY, Uuid, any_, func, literal, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv.agreements.observe import DATE_TOLERANCE_DAYS, counterparty_keys, find_match
from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.dates import add_days_iso
from api.models.platform import CashForecastRow, CashForecastRowStatus
from api.money import to_double


class Realisation(NamedTuple):
  cash_forecast_row_id: str
  transaction_id: str
  basis: Literal["proven", "guessed"]
  """proven: a name in the bank text; guessed: the only amount hit."""


def pick_realisations(rows: Iterable[Mapping[str, Any]], bank_rows: Iterable[Mapping[str, Any]], used: Collection[str] = ()) -> list[Realisation]:
  """pickRealisations: which bank row realises which forecast row. Pure: the rows and bank rows in, the pairs out. `used` holds bank rows
  that already realised a row."""
  taken = set(used)
  live = [_bank_row(t) for t in bank_rows if not t.get("is_ignored")]
  picks: list[Realisation] = []
  for row in sorted(rows, key=lambda r: (r["expected_date"], r["id"])):
    candidates = [t for t in live if t["id"] not in taken and (t["amount"] > 0 if row["direction"] == "in" else t["amount"] < 0)]
    names = counterparty_keys(None, row["note"]) | counterparty_keys(None, row["external_source"])
    match = find_match({"due_on": row["expected_date"], "amount": row["amount"], "currency": row["currency"]}, candidates, names)
    if match is None:
      continue
    taken.add(match.transaction["id"])
    picks.append(Realisation(row["id"], match.transaction["id"], match.basis))
  return picks


def _bank_row(t: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "id": t["id"],
    "date": t["date"],
    "amount": to_double(t["amount"]),
    "currency": t["currency"],
    "description": t["description"],
    "original_description": t.get("original_description"),
    "merchant_name": t.get("merchant_name"),
  }


async def realise_forecast_rows(session: AsyncSession, company_id: UUID | str, arrived: Sequence[Mapping[str, Any]]) -> dict[str, int]:
  """realiseForecastRows: realise the company's open forecast rows that the arrived bank rows (as a transaction.synced event carries them)
  pay; `{checked, realised}`. Reads the open, unlinked rows dated within the tolerance of the arrivals and the arrivals that already realised
  a row; writes status and the bank row. Raises on a failed read or write, so an outbox delivery is retried."""
  bank_rows = [t for t in arrived if not t.get("is_ignored") and isinstance(t["date"], str) and to_double(t["amount"]) != 0]
  if not bank_rows:
    return {"checked": 0, "realised": 0}
  repository = _RealiseRepository(session, UUID(str(company_id)))
  dates = [t["date"] for t in bank_rows]
  rows = await repository.open_unlinked(add_days_iso(min(dates), -DATE_TOLERANCE_DAYS), add_days_iso(max(dates), DATE_TOLERANCE_DAYS))
  if not rows:
    return {"checked": 0, "realised": 0}

  # A bank row arriving again (a re-sync, a retried delivery) is not used twice.
  used = await repository.already_used([t["id"] for t in bank_rows])
  realised = 0
  for pick in pick_realisations(rows, bank_rows, used):
    realised += await repository.realise(pick)
  return {"checked": len(rows), "realised": realised}


class _RealiseRepository:
  def __init__(self, session: AsyncSession, company_id: UUID) -> None:
    self.session = session
    self.company_id = company_id

  async def open_unlinked(self, first: str, last: str) -> list[dict[str, Any]]:
    query = (
      select(
        CashForecastRow.id,
        CashForecastRow.expected_date,
        CashForecastRow.amount,
        CashForecastRow.direction,
        CashForecastRow.currency,
        CashForecastRow.note,
        CashForecastRow.external_source,
      )
      .where(
        CashForecastRow.company_id == self.company_id,
        CashForecastRow.status == CashForecastRowStatus.OPEN,
        CashForecastRow.invoice_id.is_(None),
        CashForecastRow.supplier_invoice_id.is_(None),
        CashForecastRow.expected_date.between(func.to_date(first, "YYYY-MM-DD"), func.to_date(last, "YYYY-MM-DD")),
      )
      .order_by(CashForecastRow.expected_date, CashForecastRow.id)
    )
    return [pg_row(row) for row in (await self.session.execute(query)).mappings()]

  async def already_used(self, transaction_ids: Iterable[str]) -> set[str]:
    ids = literal([UUID(id_) for id_ in transaction_ids], ARRAY(Uuid))
    query = select(CashForecastRow.matched_transaction_id).where(
      CashForecastRow.company_id == self.company_id, CashForecastRow.matched_transaction_id == any_(ids)
    )
    return {str(id_) for id_ in await self.session.scalars(query)}

  async def realise(self, pick: Realisation) -> bool:
    """Compare-and-set on open: False when another writer closed the row first."""
    statement = (
      update(CashForecastRow)
      .where(
        CashForecastRow.company_id == self.company_id,
        CashForecastRow.id == UUID(pick.cash_forecast_row_id),
        CashForecastRow.status == CashForecastRowStatus.OPEN,
      )
      .values(status=CashForecastRowStatus.REALISED, matched_transaction_id=UUID(pick.transaction_id))
      .returning(CashForecastRow.id)
      .execution_options(synchronize_session=False)
    )
    try:
      async with self.session.begin_nested():
        return (await self.session.execute(statement)).first() is not None
    except DBAPIError as error:
      raise RuntimeError(f"forecast row update failed: {pg_error_message(error)}") from error
