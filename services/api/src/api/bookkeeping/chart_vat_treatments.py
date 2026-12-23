"""The company's momskoder and account names, as the booking paths read them off the kontoplan (port of
src/lib/bookkeeping/chart-vat-treatments.ts)."""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.vat_entries import chart_vat_treatments_of

type ChartVatTreatments = dict[str, dict[str, Any]]
"""{default_vat_treatment, default_vat_rate} by account number (vat-entries.ts ChartVatTreatments)."""

type ChartVatTreatmentsLoader = Callable[[], Awaitable[ChartVatTreatments]]
"""Resolves the company's ChartVatTreatments; see chart_vat_treatments_loader."""


async def fetch_chart_vat_treatments(session: AsyncSession, company_id: UUID | str) -> ChartVatTreatments:
  """fetchChartVatTreatments: the company's momskoder, with their momssatser, on the accounts that can report a
  reverse-charge basis, for cost_account_rc_basis_rate. BAS class 4-6 is the only range resolve_vat_treatment_ruta gives
  a ruta 20-24 box, and an account without a momskod is answered by its number, so only configured class 4-6 rows are
  read. They are the columns the momsdeklaration reads, so the producers and the declaration agree on which cost lines
  report their own basis, and at which sats."""
  async with session.begin_nested():
    rows = (
      await session.execute(
        text("""
          SELECT account_number, default_vat_treatment, default_vat_rate FROM chart_of_accounts
           WHERE company_id = CAST(:c AS uuid) AND account_class IN (4, 5, 6) AND default_vat_treatment IS NOT NULL
           ORDER BY account_number
        """),
        {"c": str(company_id)},
      )
    ).mappings()
    return chart_vat_treatments_of([dict(row) for row in rows])


def chart_vat_treatments_loader(session: AsyncSession, company_id: UUID | str) -> ChartVatTreatmentsLoader:
  """chartVatTreatmentsLoader: the momskoder loaded on first use and reused after that, so a booking that carries no
  basis pair never queries and a batch that shares one loader queries at most once. A failed load is not cached: the
  next call tries again."""
  loaded: ChartVatTreatments | None = None

  async def load() -> ChartVatTreatments:
    nonlocal loaded
    if loaded is None:
      loaded = await fetch_chart_vat_treatments(session, company_id)
    return loaded

  return load


def chart_account_names_loader(session: AsyncSession, company_id: UUID | str) -> Callable[[Sequence[str]], Awaitable[dict[str, str]]]:
  """chartAccountNamesLoader: the kontoplan names of the accounts asked, for expandVoucherLineVatCodes' renamed-basis
  check (crm#1453). One query, and only when a vat_code would book a basis pair on an account without a momskod."""

  async def load(accounts: Sequence[str]) -> dict[str, str]:
    if not accounts:
      return {}
    async with session.begin_nested():
      rows = await session.execute(
        text("SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = ANY(:accounts)"),
        {"c": str(company_id), "accounts": list(accounts)},
      )
      return {row.account_number: row.account_name for row in rows}

  return load
