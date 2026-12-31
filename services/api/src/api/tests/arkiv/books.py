"""A small company's books for the graph and the ledger facts: posted verifikat, bank rows, documents and registers."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID

from api.bookkeeping.counterparty_templates import normalize_counterparty_name
from api.tests.arkiv.conftest import insert
from api.tests.documents.conftest import insert_doc
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_VOUCHER = count(1)


@dataclass(frozen=True, slots=True)
class Books:
  session: AsyncSession
  tenant: Seeded

  async def add(self, table: str, **columns: Any) -> UUID:
    return await insert(self.session, table, company_id=self.tenant.company_id, **columns)

  async def owned(self, table: str, **columns: Any) -> UUID:
    return await self.add(table, user_id=self.tenant.user_id, **columns)

  async def account(self, number: str, name: str) -> None:
    await self.session.execute(
      text("""
        INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_type, account_class, account_group, normal_balance)
        VALUES (:c, :u, :n, :name, 'asset', :class, :group, 'debit') ON CONFLICT DO NOTHING
      """),
      {"c": self.tenant.company_id, "u": self.tenant.user_id, "n": number, "name": name, "class": int(number[0]), "group": number[:2]},
    )

  async def entry(self, day: str, lines: dict[str, int], source_type: str = "manual", source_id: UUID | None = None, **columns: Any) -> UUID:
    """A posted verifikat; a positive amount is a debit, a negative one a credit."""
    period = await scalar(
      self.session,
      "SELECT id FROM fiscal_periods WHERE company_id = :c AND CAST(:d AS date) BETWEEN period_start AND period_end",
      c=self.tenant.company_id,
      d=date.fromisoformat(day),
    )
    return await insert_posted_journal_entry(
      self.session,
      self.tenant,
      voucher_number=next(_VOUCHER),
      entry_date=date.fromisoformat(day),
      lines=[Line(account, debit_amount=max(amount, 0), credit_amount=max(-amount, 0)) for account, amount in lines.items()],
      source_type=source_type,
      source_id=source_id,
      fiscal_period_id=period,
      **columns,
    )

  async def bank_row(self, day: str, entry: UUID | None, original_description: str, amount: int = -100) -> UUID:
    return await self.owned(
      "transactions",
      journal_entry_id=entry,
      original_description=original_description,
      description=original_description,
      date=date.fromisoformat(day),
      amount=Decimal(amount),
      currency="SEK",
      is_ignored=False,
      category="uncategorized",
    )

  async def alias(self, bank_text: str, party_id: UUID) -> None:
    await self.add(
      "counterparty_aliases",
      alias_key=normalize_counterparty_name(bank_text),
      party_id=party_id,
      sample_text=bank_text,
      kind="merchant",
      source="person",
      confidence=Decimal(1),
      band="link",
    )

  async def document(self, file_name: str, doc_type: str, entry: UUID | None = None) -> UUID:
    return await insert_doc(self.session, self.tenant, file_name=file_name, doc_type=doc_type, admission_state="admitted", journal_entry_id=entry)

  async def employee(self, first_name: str, last_name: str) -> UUID:
    return await self.owned(
      "employees",
      first_name=first_name,
      last_name=last_name,
      personnummer="19800101-1234",
      personnummer_last4="1234",
      employment_start=date(2025, 1, 1),
      employment_type="employee",
    )

  async def deadline(self, title: str, due_date: str, deadline_type: str = "tax", **columns: Any) -> UUID:
    return await self.owned("deadlines", title=title, due_date=due_date, deadline_type=deadline_type, source="system", **columns)
