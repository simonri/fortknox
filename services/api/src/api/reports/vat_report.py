"""The momsdeklaration as agents and API clients read it (port of the report half of src/lib/reports/vat-close-check.ts):
gnubok_get_vat_report, gnubok_vat_review_widget and the figures of the close check.

The report is the momsdeklaration itself: compute_vat_declaration, the one projection of the ledger onto the SKV 4700 rutor, signed as
filed. A class 3 account the declaration puts in no ruta is named in the warnings, never widened into ruta 05. A reversed original is
still part of its period's books: the sale's moms is filed in its own period and the storno's reduction in the storno's.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.entry_lines import fetch_lines_by_entry_ids
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.shared_types import MomsPeriod
from api.money import round_ore, to_double
from api.parties.collation import sv_numeric_key
from api.reports.data_status import build_range_data_status
from api.reports.repository import VatCloseCheckRepository
from api.reports.vat_accounts import VAT_SETTLEMENT_NET_ACCOUNTS
from api.reports.vat_declaration import compute_vat_declaration
from api.reports.vat_declaration_checks import revenue_account_without_ruta_finding, vat_account_without_ruta_finding
from api.reports.vat_manual_filing import build_filed_amounts
from api.reports.vat_period_args import parse_vat_period_args

log = create_logger("reports/vat-close-check")

EXCLUDED_SETTLEMENT_ENTRIES_CAP = 20
EXCLUDED_SETTLEMENT_ENTRIES_NOTE = (
  "Dessa verifikat är klassade som momsredovisning (taggade vat_settlement, eller igenkända på formen: "
  + "ett momskonto mot 2650/1650, eller enbart 26xx mot skattekontot 1630) och ingår därför inte i rutorna. "
  + "Skiljer sig en ruta från huvudboken är det här förklaringen finns."
)

_MONTHS = ("Januari", "Februari", "Mars", "April", "Maj", "Juni", "Juli", "Augusti", "September", "Oktober", "November", "December")
_MOMS_PERIOD_SV: dict[MomsPeriod, str] = {"monthly": "per månad", "quarterly": "per kvartal", "yearly": "per helår (räkenskapsår)"}


class VatExcludedSettlementEntry(TypedDict):
  """One verifikat kept out of the rutor as a momsredovisning. `tagged`: source_type vat_settlement. `net_account_shape`: a
  declaration account against 2650/1650. `tax_account_shape`: only 26xx, the skattekonto 1630 and 3740."""

  journal_entry_id: str
  voucher_label: str
  entry_date: str
  source_type: str | None
  detected_by: Literal["tagged", "net_account_shape", "tax_account_shape"]


@dataclass(frozen=True, slots=True)
class VatReport:
  report: dict[str, Any]
  declaration: dict[str, Any]
  """The declaration the report shows: the close check's verdict judges exactly what would be filed."""
  period_source: str
  """Which branch of resolve_period_dates gave the range. The report's own period object is closed, so the close check discloses it."""
  excluded_settlement_entries: list[VatExcludedSettlementEntry]
  """Every one, uncapped."""
  moms_period: MomsPeriod | None
  not_declaration_period: str | None
  """The warning when the period asked for is of another cadence than moms_period: nothing is filed for it, so it has no deadline."""


async def _list_excluded_settlement_entries(
  session: AsyncSession, company_id: UUID | str, start: str, end: str, shaped: Sequence[Mapping[str, Any]]
) -> list[VatExcludedSettlementEntry]:
  """listExcludedSettlementEntries: the verifikat get_vat_declaration_totals kept out of the rutor, so an agent comparing a ruta with
  the general ledger sees what explains the gap (#2805). The totals decide; this only labels. The two shapes are disjoint on a
  2650/1650 line, so that line alone tells which one matched. By date, then voucher label."""
  tagged = await VatCloseCheckRepository(session, company_id).tagged_settlements(start, end)
  net_lines = await fetch_lines_by_entry_ids(
    session, [str(entry["id"]) for entry in shaped], "id, journal_entry_id", lambda q: q.in_("account_number", VAT_SETTLEMENT_NET_ACCOUNTS)
  )
  on_net_account = {line["journal_entry_id"] for line in net_lines}

  def named(entry: Mapping[str, Any], detected_by: Literal["tagged", "net_account_shape", "tax_account_shape"]) -> VatExcludedSettlementEntry:
    return {
      "journal_entry_id": str(entry["id"]),
      "voucher_label": format_voucher(entry, separator="-"),
      "entry_date": entry["entry_date"] or "",
      "source_type": entry["source_type"],
      "detected_by": detected_by,
    }

  entries = [
    *(named(entry, "tagged") for entry in tagged),
    *(named(entry, "net_account_shape" if str(entry["id"]) in on_net_account else "tax_account_shape") for entry in shaped),
  ]
  label_key = await sv_numeric_key((entry["voucher_label"] for entry in entries), session)
  return sorted(entries, key=lambda entry: (entry["entry_date"], label_key(entry["voucher_label"])))


async def _read_moms_period(session: AsyncSession, company_id: UUID | str) -> MomsPeriod | None:
  """readMomsPeriod: the cadence the company declares VAT in; None when not set or unreadable, and a period is then not called a
  non-declaration period."""
  try:
    settings = await VatCloseCheckRepository(session, company_id).settings()
  except Exception as err:
    log.warn("moms_period unavailable", {"companyId": str(company_id), "error": error_message(err)})
    return None
  value = settings["moms_period"] if settings else None
  return value if value in _MOMS_PERIOD_SV else None


def _period_label(period_type: str, year: int, period: int) -> str:
  if period_type == "monthly":
    return f"{_MONTHS[period - 1]} {year}"
  return f"Q{period} {year}" if period_type == "quarterly" else str(year)


def _warnings(declaration: Mapping[str, Any]) -> list[str]:
  """Pre-filing warnings. The input matching reverse-charge output lands on 2645 (EU) or 2647 (domestic, ML 16:13): either mirrors it,
  so the first fires only when both are zero."""
  rutor, totals = declaration["rutor"], declaration.get("rcInputAccountTotals") or {}

  def debit_balance(role: Literal["input_vat_reverse_charge_foreign", "input_vat_reverse_charge_domestic"]) -> float:
    total = totals.get(resolve_account_role(PINNED_JURISDICTION, role))
    return to_double(round_ore(to_double(total["debit"]) - to_double(total["credit"]))) if total else 0.0

  warnings: list[str] = []
  output = sum(to_double(rutor[ruta]) for ruta in ("ruta30", "ruta31", "ruta32"))
  if output > 0 and debit_balance("input_vat_reverse_charge_foreign") + debit_balance("input_vat_reverse_charge_domestic") == 0:
    warnings.append(
      "Omvänd betalningsskyldighet: utgående moms har bokförts (rutor 30/31/32) men ingen "
      + "beräknad ingående moms (varken 2645 EU eller 2647 inhemsk). Kontrollera att den "
      + "motsvarande ingående bokningen finns: båda sidor krävs enligt ML 2023:200."
    )
  # The same findings, in the same words, as the completeness checks give.
  if revenue := declaration.get("revenueAccountsWithoutRuta"):
    warnings.append(revenue_account_without_ruta_finding(revenue)["message"])
  if moms := declaration.get("vatAccountsWithoutRuta"):
    warnings.append(vat_account_without_ruta_finding(moms)["message"])
  return warnings


async def compute_vat_report_with_rutor(session: AsyncSession, company_id: UUID | str, args: Mapping[str, Any]) -> VatReport:
  """computeVatReportWithRutor: the report of one period and what the close check reads beside it."""
  period_type, year, period = parse_vat_period_args(args)
  computed = await compute_vat_declaration(session, company_id, period_type, year, period)
  declaration = computed["declaration"]
  start, end = declaration["period"]["start"], declaration["period"]["end"]
  excluded = await _list_excluded_settlement_entries(session, company_id, start, end, computed["settlementShapedEntries"])
  moms_period = await _read_moms_period(session, company_id)

  net = build_filed_amounts(declaration["rutor"])["net"]
  label = _period_label(period_type, year, period)
  warnings = _warnings(declaration)
  not_declaration_period = None
  if moms_period is not None and moms_period != period_type:
    not_declaration_period = (
      f"Företaget redovisar moms {_MOMS_PERIOD_SV[moms_period]} (moms_period {moms_period}): {label} "
      + f"({start}..{end}) är ingen deklarationsperiod för företaget och har inget inlämningsdatum. "
      + "Siffrorna gäller bara de datumen."
    )
    warnings.append(not_declaration_period)

  report = {
    "period": {"type": period_type, "year": year, "period": period, "start": start, "end": end},
    "period_label": label,
    "rutor": dict(declaration["rutor"]),
    # The net as filed, every ruta in whole kronor: what the momsverifikat books (crm#1171), not the öre sum in ruta49.
    "net_filed": net,
    "summary": f"Moms att betala: {net} kr" if net > 0 else f"Moms att få tillbaka: {abs(net)} kr" if net < 0 else "Noll i moms",
    "warnings": warnings,
    "excluded_settlement_entries": {
      "count": len(excluded),
      "truncated": len(excluded) > EXCLUDED_SETTLEMENT_ENTRIES_CAP,
      "note": EXCLUDED_SETTLEMENT_ENTRIES_NOTE,
      "entries": excluded[:EXCLUDED_SETTLEMENT_ENTRIES_CAP],
    },
  }
  return VatReport(report, declaration, computed["periodSource"], excluded, moms_period, not_declaration_period)


async def compute_vat_report(session: AsyncSession, company_id: UUID | str, args: Mapping[str, Any]) -> dict[str, Any]:
  """computeVatReport: the report with `data_status`, whether its figures can still change, over the momsperiod's own dates; None when
  no one fiscal period holds the momsperiod."""
  report = (await compute_vat_report_with_rutor(session, company_id, args)).report
  status = await build_range_data_status(session, company_id, from_date=report["period"]["start"], to_date=report["period"]["end"])
  return {**report, "data_status": status}
