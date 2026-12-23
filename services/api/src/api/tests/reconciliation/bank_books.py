"""The books tests/pg/bank-reconciliation-facts.pg.test.ts and bank-reconciliation-floor-and-window.pg.test.ts build: a
company with one cash account and a fiscal period per year, its verifikat and bank rows, and the bank reads run as its
signed-in owner (Accounted's `client`)."""

import itertools
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.reconciliation import bank_facts
from api.reconciliation.bank_facts import BankReconciliationFacts, get_bank_reconciliation_facts
from api.reconciliation.bank_reconciliation import get_reconciliation_status
from api.reconciliation.items import list_account_items
from api.tests.fixtures.pg import Seeded, as_user, insert_company, insert_company_member, insert_user, set_active_company
from api.tests.reconciliation.rows import L, bank_lines, cash_account, entry, fiscal_year, junction, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Amount = Decimal | int | str


@dataclass(frozen=True, slots=True)
class Books:
  session: AsyncSession
  s: Seeded
  periods: dict[str, UUID]
  cash: UUID
  reader: UUID
  """The signed-in user the reads run as."""
  numbers: Iterator[int] = field(default_factory=lambda: itertools.count(1))

  @property
  def company_id(self) -> UUID:
    return self.s.company_id

  def on(self, cash: UUID) -> "Books":
    """The same books seen from another cash account."""
    return replace(self, cash=cash)

  def read_by(self, user_id: UUID) -> "Books":
    return replace(self, reader=user_id)

  async def verifikat(self, on: str, lines: Sequence[L], *, source_type: str = "manual", reversed_after: bool = False) -> UUID:
    """A posted verifikat; `reversed_after` marks it stornerad after posting, as the storno flow does."""
    entry_id = await entry(
      self.session, self.s, next(self.numbers), lines, on=date.fromisoformat(on), source_type=source_type, fiscal_period_id=self.periods[on[:4]]
    )
    if reversed_after:
      await self.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})
    return entry_id

  async def on_bank(self, on: str, amount: Amount, *, account: str = "1930", **options: Any) -> UUID:
    """A verifikat that moves the bank account by `amount` (+ in, - out) against 3001."""
    return await self.verifikat(on, bank_lines(amount, account, other="3001"), **options)

  async def bank_row(
    self, on: str, amount: Amount, *, entry: UUID | None = None, ignored: bool = False, cash: UUID | None = None, assigned: bool = True, currency: str = "SEK"
  ) -> UUID:
    """A bank row on the books' cash account (or `cash`; none when not `assigned`), optionally pointing at a verifikat."""
    return await transaction(
      self.session,
      self.s,
      amount,
      date.fromisoformat(on),
      currency=currency,
      journal_entry_id=entry,
      cash_account_id=(cash or self.cash) if assigned else None,
      is_ignored=ignored,
    )

  async def junction(self, transaction_id: UUID, entry_id: UUID, amount: int, role: str = "bank_line") -> None:
    await junction(self.session, self.s, transaction_id, entry_id, amount, role=role)

  async def cash_account(self, ledger_account: str, currency: str = "SEK") -> UUID:
    return await cash_account(self.session, self.company_id, ledger_account, currency=currency)

  async def status(self, date_from: str | None = None, date_to: str | None = None, account: str = "1930", currency: str = "SEK") -> dict[str, Any]:
    async with as_user(self.session, self.reader):
      return await get_reconciliation_status(self.session, self.company_id, date_from, date_to, account, currency, str(self.cash), True)

  async def facts(self, date_from: str | None, date_to: str | None, *, scoped: bool = True) -> BankReconciliationFacts:
    async with as_user(self.session, self.reader):
      return await get_bank_reconciliation_facts(
        self.session, self.company_id, "1930", "SEK", str(self.cash) if scoped else None, True, date_from, date_to
      )

  async def items(self, **options: Any) -> dict[str, Any]:
    async with as_user(self.session, self.reader):
      listed = await list_account_items(self.session, self.company_id, f"bank:{self.cash}", **options)
    assert listed is not None
    return listed

  async def currency_balance(self, through: str, account: str = "1932", currency: str = "EUR") -> Decimal | None:
    """account_currency_balance: the figure, or None for unknown."""
    async with as_user(self.session, self.reader):
      company, _ = await bank_facts.readable_company(self.session, self.company_id)
      return await bank_facts._account_currency_balance(self.session, company, account, currency, date.fromisoformat(through))

  async def ib_in_currency(self, floor: str, account: str = "1930", currency: str = "SEK") -> Decimal | None:
    """account_ib_in_currency."""
    async with as_user(self.session, self.reader):
      company, _ = await bank_facts.readable_company(self.session, self.company_id)
      return await bank_facts._account_ib_in_currency(self.session, company, account, currency, date.fromisoformat(floor))


async def open_books(session: AsyncSession, *, ledger: str = "1930", currency: str = "SEK", years: Sequence[int] = (2025, 2026, 2027)) -> Books:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  await set_active_company(session, user_id, company_id)
  s = Seeded(user_id, company_id, UUID(int=0))
  periods = {str(year): await fiscal_year(session, s, year) for year in years}
  cash = await cash_account(session, company_id, ledger, currency=currency, is_primary=True)
  return Books(session, replace(s, fiscal_period_id=periods["2026"]), periods, cash, user_id)


def matches(actual: Mapping[str, Any], **expected: Any) -> None:
  """vitest's toMatchObject on one level."""
  assert {key: actual[key] for key in expected} == expected
