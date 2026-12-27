"""Seeds api.tests.fixtures.report_books into Postgres: the port of Accounted's createLedgerFakeDb over the books, with the
accounting guards on. The string ids become UUIDs; `BooksCompany.ids` maps them."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from api.models.bookkeeping import FiscalPeriod
from api.models.closing import ArsredovisningNarrative
from api.models.tenancy import CompanySettings
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  commit_checks,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_user,
)
from api.tests.fixtures.report_books import LedgerRow
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class BooksCompany:
  user_id: UUID
  company_id: UUID
  # The fixture's id (fp-2025, je-001) -> the row's.
  ids: Mapping[str, UUID]


async def seed_report_books(session: AsyncSession, books: Mapping[str, list[LedgerRow]]) -> BooksCompany:
  (company,), (settings,) = books["companies"], books["company_settings"]
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name=settings["company_name"], entity_type=company["entity_type"])
  await insert_company_member(session, company_id, user_id)
  await session.execute(
    text("UPDATE companies SET accounting_framework = :framework WHERE id = :id"), {"framework": company["accounting_framework"], "id": company_id}
  )
  session.add(CompanySettings(**{**settings, "company_id": company_id, "user_id": user_id}))
  for account in books["chart_of_accounts"]:
    side = {"account_type": "asset", "normal_balance": "debit"}
    if account["account_class"] == 2:
      side = {"account_type": "liability", "normal_balance": "credit"}
    elif account["account_class"] > 2:
      side = (
        {"account_type": "revenue", "normal_balance": "credit"} if account["account_class"] == 3 else {"account_type": "expense", "normal_balance": "debit"}
      )
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type,
                                       normal_balance, is_active, sru_code)
        VALUES (:u, :c, :account_number, :account_name, :account_class, :account_group, :account_type, :normal_balance, :is_active, :sru_code)
      """),
      {**{key: value for key, value in account.items() if key not in ("id", "company_id")}, **side, "account_group": account["account_number"][:2]}
      | {"u": user_id, "c": company_id},
    )

  ids: dict[str, UUID] = {}
  for period in books["fiscal_periods"]:
    start, end = date.fromisoformat(period["period_start"]), date.fromisoformat(period["period_end"])
    ids[period["id"]] = await insert_fiscal_period(session, user_id, company_id, period_start=start, period_end=end, name=period["name"])

  lines: dict[str, list[Line]] = {}
  for row in books["journal_entry_lines"]:
    lines.setdefault(row["journal_entry_id"], []).append(Line(row["account_number"], row["debit_amount"], row["credit_amount"]))
  for entry in books["journal_entries"]:
    period_id = ids[entry["fiscal_period_id"]]
    ids[entry["id"]] = entry_id = await insert_posted_journal_entry(
      session,
      Seeded(user_id, company_id, period_id),
      voucher_number=entry["voucher_number"],
      lines=lines[entry["id"]],
      entry_date=date.fromisoformat(entry["entry_date"]),
      description=entry["description"],
      source_type=entry["source_type"],
      reverses_id=ids.get(entry["reverses_id"]),
    )
    if entry["reverses_id"]:
      await session.execute(
        text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :id"), {"storno": entry_id, "id": ids[entry["reverses_id"]]}
      )
  await commit_checks(session)

  for period in books["fiscal_periods"]:
    values = {key: ids.get(period[key]) for key in ("previous_period_id", "opening_balance_entry_id", "closing_entry_id")}
    locked_at = datetime.fromisoformat(period["locked_at"]) if period["locked_at"] else None
    await session.execute(update(FiscalPeriod).where(FiscalPeriod.id == ids[period["id"]]).values(**values, locked_at=locked_at))
    if period["is_closed"]:
      await session.execute(update(FiscalPeriod).where(FiscalPeriod.id == ids[period["id"]]).values(is_closed=True, closed_at=locked_at))
  for narrative in books["arsredovisning_narratives"]:
    stated = {"company_id": company_id, "fiscal_period_id": ids[narrative["fiscal_period_id"]], "agm_date": date.fromisoformat(narrative["agm_date"])}
    session.add(ArsredovisningNarrative(**{**narrative, **stated}))
  await session.flush()
  return BooksCompany(user_id, company_id, ids)
