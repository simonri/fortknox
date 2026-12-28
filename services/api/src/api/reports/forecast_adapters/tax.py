"""Taxes: what has to be paid in to the skattekonto, and when (port of src/lib/forecast/adapters/tax.ts).

The money leaves the bank when the company pays in, not when Skatteverket draws, so every charge is met first by what is on the
skattekonto (the synced saldo) and by the bank payments to it already under way, in the order the charges fall due; only the rest is a
bank outflow, on the day the charge is due (62 kap. 3 § SFL).

Where each charge comes from, so that each krona counts once:

  - Skatteverket's own upcoming debits (skattekonto_transactions, status upcoming), when the company syncs its skattekonto: debited
    preliminary tax and every declaration already filed are in them.
  - F-skatt (company_settings.preliminary_tax_monthly) on its förfallodag, from the first one the company states
    (preliminary_tax_first_due_date), unless Skatteverket's upcoming debits already hold preliminary tax that day.
  - Each momsdeklaration due inside the horizon: as filed (known) when it is filed and the skattekonto is not synced; as the books show
    it so far (an estimate) when it is not filed yet, the open period included.
  - Each AGI due inside the horizon: as declared when it is on record and not yet paid (left to Skatteverket's debits once filed on a
    synced skattekonto); else the month's salary runs, or the salary estimate (salary.py) for a month without one.

A refund (negative ruta 49) and Skatteverket's credits are not projected: they land on the skattekonto, not in the bank."""

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal, NamedTuple, TypedDict, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.money import Number, round_ore
from api.reports.behandlingshistorik_values import to_number
from api.reports.forecast_adapters.repository import ForecastRepository
from api.reports.forecast_adapters.salary import SalaryTaxBasis
from api.reports.forecast_calendar import add_months, month_of, months_between
from api.reports.forecast_types import CashFlow, CashFlowKind, CashFlowRef, ForecastCaveat, ForecastWindow
from api.tax.deadline_config import TAX_DEADLINE_CONFIGS, CompanySettingsForDeadlines, get_agi_payment_due_date
from api.tax.swedish_holidays import get_next_banking_day
from api.transactions.payments.order_skattekonto_sources import resolve_skattekonto_source
from api.vat.filing_record_store import vat_period_deadline

_PRELIMINARY_TAX = re.compile("preliminärskatt", re.IGNORECASE)


class TaxCharge(TypedDict):
  due_date: str
  amount: Decimal
  """SEK, > 0."""
  kind: CashFlowKind
  source: Literal["skattekonto", "vat", "agi", "f_skatt"]
  estimate: bool
  reference: str | None
  ref: CashFlowRef | None


class UpcomingSkattekontoRow(TypedDict):
  due_date: str
  amount: Number
  """Skatteverket's sign: negative is a debit."""
  text: str


class VatPeriodDue(TypedDict):
  period: str
  """YYYY-MM, YYYY-QN or the räkenskapsår label."""
  due_date: str
  declared: Number
  """Ruta 49, signed: negative is a refund."""
  filed: bool
  open: bool
  """The period has not ended: the books so far."""


class AgiMonthDue(TypedDict):
  month: str
  """YYYY-MM, the redovisningsperiod."""
  due_date: str
  declared: Number | None
  """The declaration's tax plus avgifter, or None when there is no declaration on record."""
  filed: bool
  paid: bool


class LoadedTaxInputs(NamedTuple):
  synced: bool
  """The company syncs its skattekonto, so its saldo and Skatteverket's upcoming debits are known."""
  saldo: Decimal
  snapshot_fetched_at: datetime | None
  upcoming: list[UpcomingSkattekontoRow]
  f_skatt_monthly: Number | None
  f_skatt_dates: list[str]
  vat: list[VatPeriodDue]
  agi: list[AgiMonthDue]
  caveats: list[ForecastCaveat]


def tax_outflows(charges: Iterable[TaxCharge], available: Number, window: ForecastWindow) -> list[CashFlow]:
  """taxOutflows: the bank outflows the charges need: each met first by `available` (the skattekonto saldo plus payments to it under
  way), in due order."""
  flows: list[CashFlow] = []
  left = max(Decimal(0), round_ore(available))
  for charge in sorted(charges, key=lambda c: c["due_date"]):
    covered = min(left, charge["amount"])
    left = round_ore(left - covered)
    amount = round_ore(charge["amount"] - covered)
    day = max(charge["due_date"], window["today"])
    if amount <= 0 or day > window["end"]:
      continue
    flows.append(
      CashFlow(
        date=day,
        direction="out",
        amount=amount,
        kind=charge["kind"],
        source=charge["source"],
        estimate=charge["estimate"],
        counterparty="Skatteverket",
        reference=charge["reference"],
        ref=charge["ref"],
        confidence=None,
      )
    )
  return flows


def tax_charges(
  *,
  synced: bool,
  upcoming: Sequence[UpcomingSkattekontoRow],
  f_skatt_monthly: Number | None,
  f_skatt_dates: Sequence[str],
  vat: Sequence[VatPeriodDue],
  agi: Sequence[AgiMonthDue],
  salary_basis: Mapping[str, SalaryTaxBasis],
  window: ForecastWindow,
) -> list[TaxCharge]:
  """taxCharges: every charge inside the horizon, each krona from one source (see the module comment)."""
  charges: list[TaxCharge] = []

  def in_window(day: str) -> bool:
    return window["today"] <= day <= window["end"]

  debits = [row for row in upcoming if in_window(row["due_date"])] if synced else []
  for row in debits:
    if row["amount"] < 0:
      ref: CashFlowRef = {"type": "skattekonto", "id": row["due_date"]}
      charges.append(
        TaxCharge(
          due_date=row["due_date"], amount=round_ore(-row["amount"]), kind="known", source="skattekonto", estimate=False, reference=row["text"], ref=ref
        )
      )

  f_skatt = round_ore(f_skatt_monthly or 0)
  if f_skatt > 0:
    for due in filter(in_window, f_skatt_dates):
      if any(row["due_date"] == due and _PRELIMINARY_TAX.search(row["text"]) for row in debits):
        continue
      charges.append(TaxCharge(due_date=due, amount=f_skatt, kind="known", source="f_skatt", estimate=False, reference=month_of(due), ref=None))

  for v in vat:
    if not in_window(v["due_date"]) or v["declared"] <= 0 or (v["filed"] and synced):
      continue
    charges.append(
      TaxCharge(
        due_date=v["due_date"],
        amount=round_ore(v["declared"]),
        kind="known" if v["filed"] else "derived",
        source="vat",
        estimate=not v["filed"],
        reference=v["period"],
        ref={"type": "vat_period", "id": v["period"]},
      )
    )

  for a in agi:
    if not in_window(a["due_date"]) or a["paid"]:
      continue
    if a["declared"] is not None:
      if a["filed"] and synced:
        continue
      amount, known, estimate = round_ore(a["declared"]), a["filed"], False
    elif basis := salary_basis.get(a["month"]):
      amount, known, estimate = round_ore(basis["tax"] + basis["avgifter"]), False, basis["estimate"]
    else:
      continue
    if amount <= 0:
      continue
    charges.append(
      TaxCharge(
        due_date=a["due_date"],
        amount=amount,
        kind="known" if known else "derived",
        source="agi",
        estimate=estimate,
        reference=a["month"],
        ref={"type": "agi_period", "id": a["month"]},
      )
    )
  return charges


def f_skatt_due_dates(window: ForecastWindow, settings: Mapping[str, Any]) -> list[str]:
  """fSkattDueDates: the F-skatt förfallodagar inside the window, as the deadline calendar places them, moved to a banking day."""
  config = next(c for c in TAX_DEADLINE_CONFIGS if c.type == "f_skatt")
  generator_settings = cast(
    CompanySettingsForDeadlines,
    {
      "vat_registered": settings["vat_registered"] is True,
      "vat_taxable_base_over_40m": settings["vat_taxable_base_over_40m"] is True,
      "preliminary_tax_first_due_date": settings.get("preliminary_tax_first_due_date"),
    },
  )
  years = dict.fromkeys(int(window[edge][:4]) for edge in ("today", "end"))
  instances = [instance for year in years for instance in config.generate_dates(year, generator_settings)]
  days = [get_next_banking_day(date(i.year, i.month + 1, i.day)).isoformat() for i in instances]
  return [day for day in days if window["today"] <= day <= window["end"]]


def _vat_candidates(moms_period: str | None, window: ForecastWindow) -> list[dict[str, Any]]:
  """The moms periods whose payment could fall inside the window."""
  months = [(int(m[:4]), int(m[5:7])) for m in months_between(add_months(month_of(window["today"]), -3), month_of(window["end"]))]
  if moms_period == "monthly":
    periods = months
  elif moms_period == "quarterly":
    periods = list(dict.fromkeys((year, (month + 2) // 3) for year, month in months))
  elif moms_period == "yearly":
    this_year = int(window["today"][:4])
    periods = [(this_year + offset, 1) for offset in (-1, 0, 1)]
  else:
    return []
  return [{"kind": "vat_declaration", "periodType": moms_period, "year": year, "period": period} for year, period in periods]


async def _load_vat(session: AsyncSession, company_id: UUID | str, settings: Mapping[str, Any], window: ForecastWindow) -> list[VatPeriodDue]:
  if settings["vat_registered"] is not True:
    return []
  dues: list[VatPeriodDue] = []
  for source in _vat_candidates(settings["moms_period"], window):
    # A cheap look at the deadline first; only a period due inside the window is computed from the books.
    placed = await vat_period_deadline(session, company_id, source)
    if not placed["due_date"] or not window["today"] <= placed["due_date"] <= window["end"]:
      continue
    resolved = await resolve_skattekonto_source(session, company_id, source, window["today"])
    if not resolved["ok"]:
      raise RuntimeError(f"VAT declaration {placed['tax_period']} could not be computed")
    due = resolved["due"]
    dues.append(
      {
        "period": due["tax_period"],
        "due_date": due["due_date"] or placed["due_date"],
        "declared": due["declared"],
        "filed": due["filed"],
        "open": due["nothing_due"] == "period_not_ended",
      }
    )
  return dues


async def _load_agi(session: AsyncSession, company_id: UUID | str, settings: Mapping[str, Any], window: ForecastWindow) -> list[AgiMonthDue]:
  dues: list[AgiMonthDue] = []
  size = {key: settings[key] is True for key in ("vat_registered", "vat_taxable_base_over_40m")}
  for month in months_between(add_months(month_of(window["today"]), -2), month_of(window["end"])):
    year, m = int(month[:4]), int(month[5:7])
    day = get_agi_payment_due_date(year, m, size)
    if not day or not window["today"] <= day <= window["end"]:
      continue
    resolved = await resolve_skattekonto_source(session, company_id, {"kind": "agi", "year": year, "month": m}, window["today"])
    if not resolved["ok"]:
      # No declaration on record: the salary runs or the estimate (salary.py) carry the month.
      dues.append({"month": month, "due_date": day, "declared": None, "filed": False, "paid": False})
      continue
    due = resolved["due"]
    dues.append(
      {
        "month": month,
        "due_date": due["due_date"] or day,
        "declared": due["declared"],
        "filed": due["filed"],
        "paid": due["nothing_due"] == "already_paid",
      }
    )
  return dues


def _reported_saldo(snapshot: Any) -> Decimal | None:
  """The saldo of the last skattekonto sync, or None when there is none to read."""
  saldo = snapshot.get("saldo") if isinstance(snapshot, dict) else None
  if not isinstance(saldo, dict) or "saldoSkatteverket" not in saldo:
    return None
  amount = to_number(saldo["saldoSkatteverket"])
  return round_ore(amount) if math.isfinite(amount) else None


async def load_tax_inputs(session: AsyncSession, company_id: UUID | str, window: ForecastWindow) -> LoadedTaxInputs:
  repository = ForecastRepository(session, company_id)
  settings = await repository.tax_settings()
  snapshot = await repository.skattekonto_snapshot()
  saldo = _reported_saldo(snapshot)
  fetched_at = snapshot.get("fetchedAt") if isinstance(snapshot, dict) else None
  vat = await _load_vat(session, company_id, settings, window)
  agi = await _load_agi(session, company_id, settings, window)

  caveats: list[ForecastCaveat] = []
  if saldo is None:
    caveats.append(
      {
        "code": "SKATTEKONTO_NOT_SYNCED",
        "message_sv": ("Skattekontot är inte kopplat till Skatteverket, så saldot där är okänt: prognosen räknar med att varje skatt betalas in från banken."),
        "message_en": ("The skattekonto is not connected to Skatteverket, so its saldo is unknown: the forecast assumes every tax is paid in from the bank."),
      }
    )
  if any(not v["filed"] and v["declared"] > 0 for v in vat):
    caveats.append(
      {
        "code": "VAT_ESTIMATED",
        "message_sv": "Momsen för perioder som inte är deklarerade är uppskattad från bokföringen hittills.",
        "message_en": "VAT for periods not yet declared is estimated from the books so far.",
      }
    )
  return LoadedTaxInputs(
    synced=saldo is not None,
    saldo=saldo or Decimal(0),
    snapshot_fetched_at=datetime.fromtimestamp(fetched_at / 1000, UTC) if type(fetched_at) in (int, float) else None,
    upcoming=await repository.upcoming_skattekonto_rows(),
    f_skatt_monthly=settings["preliminary_tax_monthly"],
    f_skatt_dates=f_skatt_due_dates(window, settings),
    vat=vat,
    agi=agi,
    caveats=caveats,
  )
