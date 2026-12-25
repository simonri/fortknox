"""Mark AGI periods paid from booked skattekonto rows (extensions/general/skatteverket/lib/agi-tax-settlement.ts).

When Skatteverket books the AGI debit and the account is not in deficit, the period's tax is settled: agi_declarations.tax_paid_at is
set, so the salary UI stops showing the period as unpaid. The test environment books one row "Arbetsgivardeklaration YYYYMM" of
tax + avgifter, production two: "Avdragen skatt <månad> <år>" and "Arbetsgivaravgift <månad> <år>".

Strict on purpose. A deficit means something is unpaid, so nothing is marked; amounts must match to the öre, and the pair needs exactly
one row of each kind. Corrections, partial draws and duplicates are left to the manual mark-paid button."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.logger import create_logger
from api.common.swedish_months import SWEDISH_MONTH_NAMES
from api.common.zod import compile_js_regex, js_trim
from api.reconciliation import db
from api.reconciliation.skattekonto_latest import as_amount
from api.reconciliation.skattekonto_ledger_plan import to_ore
from api.skatteverket.skattekonto_match import SWEDISH_MONTH_NUMBERS, Period, parse_numeric_agi_period
from api.skatteverket.token_store import written

log = create_logger("agi-tax-settlement")

_MONTHS = "|".join(SWEDISH_MONTH_NAMES)

# Anchored to the whole text: "Beslut 260703 arbetsgivaravgift mars 2026" names the same keyword and period but is a correction with an
# arbitrary amount.
_TAX_DRAW = compile_js_regex(rf"^avdragen skatt\s+({_MONTHS})\s+(\d{{4}})\s*$", ignore_case=True)
_AVGIFT_DRAW = compile_js_regex(rf"^arbetsgivaravgift\s+({_MONTHS})\s+(\d{{4}})\s*$", ignore_case=True)


@dataclass(frozen=True, slots=True)
class _Draw:
  date: str
  ore: int


@dataclass(slots=True)
class _PeriodDraws:
  tax: list[_Draw] = field(default_factory=list)
  avgift: list[_Draw] = field(default_factory=list)
  combined: list[_Draw] = field(default_factory=list)


def _classify_draw(transaktionstext: str) -> tuple[Literal["tax", "avgift", "combined"], Period] | None:
  trimmed = js_trim(transaktionstext)
  for kind, pattern in (("tax", _TAX_DRAW), ("avgift", _AVGIFT_DRAW)):
    if match := pattern.search(trimmed):
      year = int(match[2])
      return (kind, (year, SWEDISH_MONTH_NUMBERS[match[1].lower()])) if 2000 <= year <= 2100 else None  # type: ignore[return-value]
  period = parse_numeric_agi_period(trimmed)
  return ("combined", period) if period else None


def _settlement_date(draws: _PeriodDraws, declaration: Mapping[str, Any]) -> str | None:
  """The date the period was settled, None when the booked rows do not prove it: one combined row of the whole amount, or one tax and
  one avgift row of their own totals (settled on the later date)."""
  total = to_ore(declaration["total_tax"] + declaration["total_avgifter"])
  for draw in draws.combined:
    if draw.ore == total:
      return draw.date
  if not draws.combined and len(draws.tax) == 1 and len(draws.avgift) == 1:
    tax, avgift = draws.tax[0], draws.avgift[0]
    if tax.ore == to_ore(declaration["total_tax"]) and avgift.ore == to_ore(declaration["total_avgifter"]):
      return max(tax.date, avgift.date)
  return None


async def settle_agi_tax_payments(session: AsyncSession, company_id: UUID | str, booked_rows: Sequence[Mapping[str, Any]], saldo: Decimal) -> int:
  """Set tax_paid_at on the declarations whose debit is booked; answers how many. Best effort: never raises."""
  try:
    return await _settle(session, company_id, booked_rows, saldo)
  except Exception as err:
    log.warn("agi settlement failed", {"companyId": str(company_id), "message": str(err)})
    return 0


async def _settle(session: AsyncSession, company_id: UUID | str, booked_rows: Sequence[Mapping[str, Any]], saldo: Decimal) -> int:
  if saldo < 0:
    return 0
  draws_by_period: dict[Period, _PeriodDraws] = {}
  for row in booked_rows:
    belopp = as_amount(row["belopp_skatteverket"])
    if belopp >= 0 or not (classified := _classify_draw(row["transaktionstext"])):
      continue
    kind, period = classified
    getattr(draws_by_period.setdefault(period, _PeriodDraws()), kind).append(_Draw(row["transaktionsdatum"], to_ore(-belopp)))
  if not draws_by_period:
    return 0

  try:
    async with session.begin_nested():
      unpaid = await db.rows(
        session,
        """
        SELECT id, period_year, period_month, total_tax, total_avgifter FROM agi_declarations
         WHERE company_id = CAST(:c AS uuid) AND period_year = ANY(:years) AND period_month = ANY(:months) AND tax_paid_at IS NULL
        """,
        {"c": str(company_id), "years": [year for year, _ in draws_by_period], "months": [month for _, month in draws_by_period]},
      )
  except DBAPIError as e:
    log.warn("agi settlement lookup failed", {"companyId": str(company_id), "message": pg_error_message(e)})
    return 0
  declarations = {(row["period_year"], row["period_month"]): row for row in unpaid}

  settled = 0
  for period, draws in draws_by_period.items():
    declaration = declarations.get(period)
    if not declaration:
      continue
    paid_date = _settlement_date(draws, declaration)
    if not paid_date:
      # Refusing leaves a trace: a rounding divergence would otherwise block the period with nothing to diagnose. Amounts only, the
      # texts can carry personal data.
      log.info(
        "agi settlement candidates did not match declared amounts",
        {
          "companyId": str(company_id),
          "period": f"{period[0]}-{period[1]:02d}",
          "declaredTaxOre": to_ore(declaration["total_tax"]),
          "declaredAvgifterOre": to_ore(declaration["total_avgifter"]),
          "taxDrawsOre": [draw.ore for draw in draws.tax],
          "avgiftDrawsOre": [draw.ore for draw in draws.avgift],
          "combinedDrawsOre": [draw.ore for draw in draws.combined],
          "taxDrawCount": len(draws.tax),
          "avgiftDrawCount": len(draws.avgift),
          "combinedDrawCount": len(draws.combined),
        },
      )
      continue
    try:
      paid_at = datetime.fromisoformat(paid_date).replace(tzinfo=UTC)
      await written(session, lambda declaration_id=declaration["id"], paid_at=paid_at: _mark_paid(session, company_id, declaration_id, paid_at))  # type: ignore[misc]
    except DBAPIError as e:
      log.warn("agi settlement update failed", {"companyId": str(company_id), "declarationId": declaration["id"], "message": pg_error_message(e)})
      continue
    settled += 1
  return settled


async def _mark_paid(session: AsyncSession, company_id: UUID | str, declaration_id: str, paid_at: datetime) -> None:
  await session.execute(
    text("UPDATE agi_declarations SET tax_paid_at = :at WHERE id = :id AND company_id = :c AND tax_paid_at IS NULL"),
    {"at": paid_at, "id": declaration_id, "c": company_id},
  )
