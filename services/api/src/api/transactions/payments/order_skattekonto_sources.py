"""What a filed declaration asks to have on the skattekonto, for a bank payment in to it (port of
src/lib/payments/orders/skattekonto-sources.ts, ported early by banking.api.10 and .15): the momsdeklaration's ruta 49, or the AGI's avdragen
skatt plus arbetsgivaravgifter, with the day the money must be there (62 kap. 3 § SFL) and whether the declaration is on record as filed.

SkattekontoSourceFields (SKATTEKONTO_SOURCE_FIELDS with refineSkattekontoSource) and to_skattekonto_source are how a caller names what a
payment pays, the same on every door (the dashboard route and payment-orders.prepare). The rest reads the declarations.

Proposed, never invented:
  - VAT: ruta 49 as filed, every ruta in whole kronor and 49 their net (compute_vat_declaration, build_filed_amounts), due on the period's
    deadline: the deadline row when the company has one, else the day the generator would give it (vat_period_deadline).
  - AGI: the declaration's stored totals, what the tax payment file pays and Skatteverket draws, due on the day the deadline configuration
    gives the month (get_agi_payment_due_date). An unfiled declaration of a month in which another live run is also paid out holds one run's
    totals, and is refused (AGI_PAYMENT_PERIOD_CONFLICT, crm#1768): so is a payment of everything due on its due day, which cannot be
    summed without it.

Everything declared due on one day (due_date): the momsdeklaration and the AGI(s) whose payment day is that day, each read by its own
resolver and summed, because Skatteverket draws them from the same account on the same day. A part that asks for nothing (a refund in ruta
49, zero, already paid, a period not ended) is left out and reported, never netted against the rest.

Nothing here nets the synced skattekonto saldo against the declaration: the caller shows the saldo as information. The declarations are
wire objects (SkattekontoSourceDue, SkattekontoDueDateDue) with the TS's keys.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.api_schemas._shared import SaneIsoDate, Uuid
from api.common.dates import has_ended
from api.common.zod import OMIT, RefineCtx, ZInt, ZodModel, gte, lte, zod_refine
from api.money import round_ore, sum_ore
from api.reports import service as reports_service
from api.tax import service as tax_service
from api.vat import service as vat_service

_DECLARATION_FIELDS = ("period_type", "year", "period", "month", "fiscal_period_id")
"""The fields that name one declaration."""


class SkattekontoSourceFields(ZodModel):
  """next_charge (the default) is what the synced skattekonto lacks for its next charge; vat_declaration and agi name a
  declaration by its period; due_date names a day and pays every declaration due on it."""

  source: Annotated[
    Literal["next_charge", "vat_declaration", "agi", "due_date"],
    Field(
      description=(
        "What the payment pays. next_charge (default): what the synced skattekonto lacks for its next charge. vat_declaration: "
        + "the momsdeklaration of period_type/year/period (ruta 49, due on its deadline). agi: the arbetsgivardeklaration of "
        + "year/month (avdragen skatt + arbetsgivaravgifter, due the 12th, 17th in January and August). due_date: everything "
        + "declared due on due_date (the momsdeklaration and the AGI due that day) as one payment."
      )
    ),
  ] = OMIT
  period_type: Annotated[Literal["monthly", "quarterly", "yearly"], Field(description="vat_declaration: the momsperiod length.")] = OMIT
  year: Annotated[
    ZInt,
    gte(2000),
    lte(2100),
    Field(description="vat_declaration and agi: calendar year of the period; for yearly VAT, the year the räkenskapsår ends."),
  ] = OMIT
  period: Annotated[ZInt, gte(1), lte(12), Field(description="vat_declaration: 1-12 monthly, 1-4 quarterly, 1 yearly.")] = OMIT
  month: Annotated[ZInt, gte(1), lte(12), Field(description="agi: the redovisningsperiod, the month the pay went out (1-12).")] = OMIT
  fiscal_period_id: Annotated[
    Uuid, Field(description="vat_declaration, yearly only: the räkenskapsår whose bounds the period takes, for a broken fiscal year.")
  ] = OMIT
  due_date: Annotated[SaneIsoDate, Field(description="due_date: YYYY-MM-DD, the day the declarations must be paid by (e.g. 2026-11-12).")] = OMIT

  @zod_refine
  def _refine_skattekonto_source(self) -> "SkattekontoSourceFields":
    """refineSkattekontoSource: each source's required fields, and no declaration fields without one."""
    ctx = RefineCtx()
    given = [field for field in _DECLARATION_FIELDS if getattr(self, field) is not None]
    if self.source != "due_date" and self.due_date is not None:
      ctx.add("due_date is for source due_date only.", ["due_date"])
    if self.source == "due_date":
      if self.due_date is None:
        ctx.add("due_date needs due_date.", ["due_date"])
      for field in given:
        ctx.add("due_date pays every declaration due that day: name no period.", [field])
    elif self.source == "vat_declaration":
      for field in ("period_type", "year", "period"):
        if field not in given:
          ctx.add(f"vat_declaration needs {field}.", [field])
      if self.period_type == "quarterly" and self.period is not None and self.period > 4:
        ctx.add("For quarterly period_type, period must be 1-4.", ["period"])
      if self.period_type == "yearly" and self.period is not None and self.period != 1:
        ctx.add("For yearly period_type, period must be 1.", ["period"])
      if self.fiscal_period_id and self.period_type != "yearly":
        ctx.add("fiscal_period_id is for a yearly period only.", ["fiscal_period_id"])
    elif self.source == "agi":
      for field in ("year", "month"):
        if field not in given:
          ctx.add(f"agi needs {field}.", [field])
    else:
      for field in given:
        ctx.add("Name source vat_declaration or agi to pay a declaration.", [field])
    ctx.done()
    return self


def to_skattekonto_source(value: SkattekontoSourceFields) -> dict[str, Any] | None:
  """toSkattekontoSource: the validated fields as a source; None for the next charge."""
  if value.source == "vat_declaration" and value.period_type and value.year is not None and value.period is not None:
    return {
      "kind": "vat_declaration",
      "periodType": value.period_type,
      "year": value.year,
      "period": value.period,
      "fiscalPeriodId": value.fiscal_period_id,
    }
  if value.source == "agi" and value.year is not None and value.month is not None:
    return {"kind": "agi", "year": value.year, "month": value.month}
  if value.source == "due_date" and value.due_date is not None:
    return {"kind": "due_date", "dueDate": value.due_date}
  return None


# ── one declaration ─────────────────────────────────────────────────────────────────────────────────────────────


def _nothing_due_for(declared: Decimal) -> str | None:
  """Why a declaration asks for no payment: it declares money back (refund) or nothing (zero)."""
  if declared < 0:
    return "refund"
  return "zero" if declared == 0 else None


async def _resolve_vat_declaration(
  session: AsyncSession, company_id: UUID | str, source: Mapping[str, Any], today: str, placed: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  """`placed` is the period's deadline when the caller has read it already (the due-date search)."""
  try:
    async with session.begin_nested():
      computed = await reports_service.compute_vat_declaration(
        session, company_id, source["periodType"], source["year"], source["period"], fiscal_period_id=source.get("fiscalPeriodId")
      )
  except Exception as e:
    reason = pg_error_message(e) if isinstance(e, DBAPIError) else str(e)
    return {"ok": False, "code": "VAT_REPORT_GENERATION_FAILED", "details": {"reason": reason}}
  deadline = placed or await vat_service.vat_period_deadline(session, company_id, _period(source))
  declaration = computed["declaration"]
  declared = reports_service.build_filed_amounts(declaration["rutor"])["net"]
  period_end = declaration["period"]["end"]
  # A period that has not ended has no declaration yet: what the books show so far is not what will be filed.
  nothing_due = _nothing_due_for(declared) if has_ended(period_end, today) else "period_not_ended"
  return {
    "ok": True,
    "due": {
      "kind": "vat_declaration",
      "tax_period": deadline["tax_period"],
      "declared": declared,
      "due_date": deadline["due_date"],
      "filed": deadline["filed"],
      "paid_at": None,
      "payable": None if nothing_due else declared,
      "nothing_due": nothing_due,
      "paid_from": period_end,
    },
  }


def _period(source: Mapping[str, Any]) -> dict[str, Any]:
  return {key: source[key] for key in ("periodType", "year", "period")}


async def _resolve_agi(session: AsyncSession, company_id: UUID | str, source: Mapping[str, Any]) -> dict[str, Any]:
  year, month = source["year"], source["month"]
  tax_period = f"{year}-{month:02d}"
  row = (
    await session.execute(
      text("""
        SELECT a.status, a.total_tax, a.total_avgifter, to_json(a.tax_paid_at) #>> '{}' AS tax_paid_at, a.salary_run_id,
               cs.vat_registered, cs.vat_taxable_base_over_40m,
               (SELECT d.is_completed FROM deadlines d
                 WHERE d.company_id = a.company_id AND d.tax_deadline_type = 'arbetsgivardeklaration' AND d.tax_period = :period
                   AND d.dismissed_at IS NULL LIMIT 1) AS deadline_completed
          FROM agi_declarations a LEFT JOIN company_settings cs ON cs.company_id = a.company_id
         WHERE a.company_id = :c AND a.period_year = :year AND a.period_month = :month
      """),
      {"c": company_id, "period": tax_period, "year": year, "month": month},
    )
  ).one_or_none()
  if row is None:
    return {"ok": False, "code": "SKATTEKONTO_PAYMENT_AGI_NOT_FOUND", "details": {"tax_period": tax_period}}

  size = {"vat_registered": row.vat_registered is True, "vat_taxable_base_over_40m": row.vat_taxable_base_over_40m is True}
  due_date = tax_service.get_agi_payment_due_date(year, month, size)
  # One run's totals while another live run is paid out in the month: never paid. A month marked paid asks for nothing either way
  # (already_paid below).
  if not row.tax_paid_at:
    stored = {"salary_run_id": row.salary_run_id, "status": row.status, "period_year": year, "period_month": month}
    if conflict := await tax_service.read_agi_payment_period_conflict(session, company_id, stored):
      details = {**conflict["details"], "tax_period": tax_period, "due_date": due_date}
      return {"ok": False, "code": conflict["code"], "details": details, "messageSv": conflict["messageSv"]}

  # The stored totals are whole kronor since the whole-krona change, öre on legacy rows: the sum to the öre is what the tax payment file
  # pays either way.
  declared = round_ore(row.total_tax + row.total_avgifter)
  nothing_due = "already_paid" if row.tax_paid_at else _nothing_due_for(declared)
  return {
    "ok": True,
    "due": {
      "kind": "agi",
      "tax_period": tax_period,
      "declared": declared,
      "due_date": due_date,
      "filed": row.status in tax_service.AGI_RECEIPT_STATUSES or row.deadline_completed is True,
      "paid_at": row.tax_paid_at,
      "payable": None if nothing_due else declared,
      "nothing_due": nothing_due,
      # Pay goes out, and the AGI is generated, inside the month itself.
      "paid_from": f"{tax_period}-01",
    },
  }


async def resolve_skattekonto_source(session: AsyncSession, company_id: UUID | str, source: Mapping[str, Any], today: str) -> dict[str, Any]:
  """resolveSkattekontoSource: what the declaration asks to have on the skattekonto, and by when: `{ok: True, due}`, a
  SkattekontoSourceDue {kind, tax_period, declared (signed), due_date, filed, paid_at, payable (None with nothing_due saying why:
  refund, zero, already_paid or period_not_ended), nothing_due, paid_from (a bank payment to the skattekonto created on or after it may
  already pay the declaration)}, or `{ok: False, code, details, messageSv?}`."""
  if source["kind"] == "vat_declaration":
    return await _resolve_vat_declaration(session, company_id, source, today)
  return await _resolve_agi(session, company_id, source)


# ── everything declared due on one day ──────────────────────────────────────────────────────────────────────────


def _month_before(iso: str, back: int) -> tuple[int, int]:
  """The (year, month) `back` months before the month of an ISO day."""
  year, month = divmod(int(iso[:4]) * 12 + int(iso[5:7]) - 1 - back, 12)
  return year, month + 1


def _vat_candidates(due_date: str, moms_period: str | None) -> list[dict[str, Any]]:
  """The moms periods whose payment could fall on `due_date`, for the cadence the company reports moms in; each is kept only when its own
  deadline says so. A monthly period is due one or two months after it (above or below the SEK 40M base), a quarter within three, a
  räkenskapsår within the next calendar year."""
  if moms_period == "monthly":
    periods = [_month_before(due_date, back) for back in (1, 2)]
  elif moms_period == "quarterly":
    periods = [(year, month // 3) for year, month in (_month_before(due_date, back) for back in (1, 2, 3)) if month % 3 == 0]
  elif moms_period == "yearly":
    periods = [(int(due_date[:4]) - 1, 1), (int(due_date[:4]), 1)]
  else:
    return []
  return [{"kind": "vat_declaration", "periodType": moms_period, "year": year, "period": period} for year, period in periods]


def _same_declaration(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
  keys = ("kind", "year", "month") if a["kind"] == "agi" else ("kind", "periodType", "year", "period")
  return all(a[key] == b.get(key) for key in keys)


async def resolve_skattekonto_due_date(
  session: AsyncSession, company_id: UUID | str, due_date: str, today: str, known: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  """resolveSkattekontoDueDate: everything the company has declared due on `due_date`: the momsdeklaration of its moms cadence and the
  AGI(s) whose payment day is that day, summed into one payment: `{ok: True, combined, parts}`, where combined is {due_date, total,
  components: [{source, period, amount}], excluded: [{source, period, declared, reason}]} and parts every declaration due that day,
  payable or not, moms first; or `{ok: False, code, details, messageSv?}`. `known` ({source, due}) is a declaration the caller resolved
  already: it is taken as is instead of being read again."""
  settings = (await session.execute(text("SELECT vat_registered, moms_period FROM company_settings WHERE company_id = :c"), {"c": company_id})).one_or_none()

  def is_known(source: Mapping[str, Any]) -> bool:
    return known is not None and _same_declaration(source, known["source"])

  parts: list[dict[str, Any]] = []
  # A cheap look at each moms period's deadline first; only the period due that day is computed from the books.
  for source in _vat_candidates(due_date, settings.moms_period) if settings and settings.vat_registered else []:
    if is_known(source):
      continue
    placed = await vat_service.vat_period_deadline(session, company_id, _period(source))
    if placed["due_date"] != due_date:
      continue
    resolved = await _resolve_vat_declaration(session, company_id, source, today, placed)
    if not resolved["ok"]:
      return resolved
    parts.append(resolved["due"])

  # An AGI is paid the month after its redovisningsperiod; two months are asked so the resolver's due date, not this list, decides.
  for year, month in (_month_before(due_date, 1), _month_before(due_date, 2)):
    source = {"kind": "agi", "year": year, "month": month}
    if is_known(source):
      continue
    resolved = await _resolve_agi(session, company_id, source)
    if resolved["ok"]:
      if resolved["due"]["due_date"] == due_date:
        parts.append(resolved["due"])
    # An AGI due that day holding one run's totals (crm#1768): the day's sum is not known without it, and the rest paid alone would read as
    # the day. A month without an AGI has nothing declared: no part.
    elif resolved["code"] == "AGI_PAYMENT_PERIOD_CONFLICT" and resolved["details"]["due_date"] == due_date:
      return resolved
  # The caller's declaration counts when due that day, also outside the cadence's candidates (a period of another cadence, a company not
  # marked VAT registered).
  if known and known["due"]["due_date"] == due_date:
    parts.append(known["due"])
  parts.sort(key=lambda part: part["kind"] != "vat_declaration")

  components = [{"source": p["kind"], "period": p["tax_period"], "amount": p["payable"]} for p in parts if p["payable"] is not None]
  excluded = [
    {"source": p["kind"], "period": p["tax_period"], "declared": p["declared"], "reason": p["nothing_due"] or "zero"} for p in parts if p["payable"] is None
  ]
  combined = {"due_date": due_date, "total": sum_ore(c["amount"] for c in components), "components": components, "excluded": excluded}
  return {"ok": True, "combined": combined, "parts": parts}
