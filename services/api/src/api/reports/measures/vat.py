"""Moms att betala (vat_period): ruta 49 of the momsdeklaration, down to the lines the declaration reads (port of the VAT measure
of src/lib/measures/definitions.ts)."""

# ruff: noqa: E501 - the definitions and sentences are kept on one line, verbatim from the TS

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError

from api.common.db_error import db_error
from api.common.handles.format import to_handle
from api.money import round_ore
from api.reports.data_status import build_report_data_status
from api.reports.measures.explain import printed, sort_lines, ties_out
from api.reports.measures.params import fiscal_period_containing
from api.reports.measures.types import (
  MeasureBreakdown,
  MeasureCaveat,
  MeasureComputed,
  MeasureContext,
  MeasureContributor,
  MeasureDefinition,
  MeasureJournalLine,
  VatPeriodScope,
)
from api.reports.trial_balance import fetch_trial_balance_chart
from api.reports.vat_accounts import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.reports.vat_declaration import RUTA_49_TERMS, compute_vat_declaration, load_vat_declaration_ledger, vat_ruta_contributions
from api.vat.declaration_totals_rpc import get_vat_ruta_source_lines

VAT_LINE_PAGE = 500
# Pages per account the drill-down reads before it stops and says so.
VAT_LINE_MAX_PAGES = 10
_RUTA_49_SIGN = dict(RUTA_49_TERMS)
_ZERO = Decimal(0)


async def _vat_lines_for_account(ctx: MeasureContext, start: str, end: str, account: str) -> tuple[list[MeasureJournalLine], bool]:
  """The account's lines through the ruta drill-down's read, which drops exactly the entries the declaration's totals drop
  (momsredovisning, the closing entry), and whether they are all of them."""
  lines: list[MeasureJournalLine] = []
  cursor: tuple[Any, ...] = ()
  for _ in range(VAT_LINE_MAX_PAGES):
    try:
      rows = await get_vat_ruta_source_lines(
        ctx.session,
        UUID(str(ctx.company_id)),
        date.fromisoformat(start),
        date.fromisoformat(end),
        [account],
        VAT_ACCOUNTS,
        VAT_SETTLEMENT_NET_ACCOUNTS,
        *cursor,
        limit=VAT_LINE_PAGE + 1,
      )
    except DBAPIError as error:
      raise db_error(error, "get_vat_ruta_source_lines failed") from error
    page = rows[:VAT_LINE_PAGE]
    lines.extend(
      {
        "journal_entry_id": str(row["journal_entry_id"]),
        "handle": to_handle("journal_entry", str(row["journal_entry_id"])),
        "voucher_series": row["voucher_series"] or "A",
        "voucher_number": row["voucher_number"],
        "date": row["entry_date"].isoformat(),
        "account_number": account,
        "description": row["description"] or "",
        "debit": round_ore(row["debit_amount"] or _ZERO),
        "credit": round_ore(row["credit_amount"] or _ZERO),
      }
      for row in page
    )
    if len(rows) <= VAT_LINE_PAGE:
      return lines, True
    last = page[-1]
    cursor = (last["entry_date"], last["voucher_number"], last["journal_entry_id"], last["line_id"])
  return lines, False


def _caveats(computed: dict[str, Any], year: int) -> list[MeasureCaveat]:
  declaration = computed["declaration"]
  start, end = declaration["period"]["start"], declaration["period"]["end"]
  caveats: list[MeasureCaveat] = []
  if computed["periodSource"] == "calendar_fallback":
    caveats.append(
      {
        "code": "VAT_PERIOD_CALENDAR_FALLBACK",
        "message_sv": (
          f"Inget räkenskapsår slutar under {year}, så helårsmomsen räknades på kalenderåret {start} till {end}. Kontrollera perioden vid brutet räkenskapsår."
        ),
        "message_en": (
          f"No fiscal year ends in {year}, so the yearly VAT was computed over the calendar year {start} to {end}. Check the period for a broken fiscal year."
        ),
      }
    )
  if accounts := ", ".join(a["account_number"] for a in declaration["revenueAccountsWithoutRuta"]):
    caveats.append(
      {
        "code": "VAT_REVENUE_ACCOUNTS_WITHOUT_RUTA",
        "message_sv": f"Intäktskonton med saldo i perioden saknar momskod och ingår inte i någon ruta ({accounts}). Om försäljningen där var momspliktig utan bokförd moms är ruta 49 för låg.",
        "message_en": f"Revenue accounts with a balance in the period have no VAT code and reach no ruta ({accounts}). If those sales carried VAT that was not booked, ruta 49 is too low.",
      }
    )
  if accounts := ", ".join(a["account_number"] for a in declaration["vatAccountsWithoutRuta"]):
    caveats.append(
      {
        "code": "VAT_ACCOUNTS_WITHOUT_RUTA",
        "message_sv": f"Momskonton med saldo i perioden hör inte till någon ruta ({accounts}), så momsen på dem ingår inte i ruta 49. Ange momsruta på kontona, eller bekräfta att momsen redovisas på annat sätt (till exempel OSS).",
        "message_en": f"VAT accounts with a balance in the period reach no ruta ({accounts}), so their VAT is not in ruta 49. Set a VAT box on the accounts, or confirm the VAT is reported elsewhere (OSS, for example).",
      }
    )
  return caveats


async def _vat_payable(ctx: MeasureContext, scope: VatPeriodScope) -> MeasureComputed[dict[str, Any]]:
  computed = await compute_vat_declaration(ctx.session, ctx.company_id, scope.period_type, scope.year, scope.period, fiscal_period_id=scope.fiscal_period_id)
  declaration = computed["declaration"]
  start, end = declaration["period"]["start"], declaration["period"]["end"]
  fiscal_period = await fiscal_period_containing(ctx.session, ctx.company_id, end)
  data_status = None
  if fiscal_period and start >= fiscal_period["period_start"]:
    data_status = await build_report_data_status(ctx.session, ctx.company_id, period_id=fiscal_period["id"], from_date=start, to_date=end)
  return MeasureComputed(
    {
      "value": declaration["rutor"]["ruta49"],
      "count": None,
      "as_of": end,
      "period": {"start": start, "end": end, "fiscal_period_id": fiscal_period["id"] if fiscal_period else None},
      "caveats": _caveats(computed, scope.year),
      "data_status": data_status,
    },
    declaration,
  )


async def _explain_vat_payable(ctx: MeasureContext, _scope: VatPeriodScope, computed: MeasureComputed[dict[str, Any]]) -> MeasureBreakdown:
  start, end = computed.source["period"]["start"], computed.source["period"]["end"]
  value = computed.result["value"]
  ledger = await load_vat_declaration_ledger(ctx.session, ctx.company_id, start, end)
  names = {row["account_number"]: row["account_name"] for row in await fetch_trial_balance_chart(ctx.session, ctx.company_id)}
  parts = [part for part in vat_ruta_contributions(ledger["totals"], ledger["dynamic_vat_accounts"]) if part["box"] in _RUTA_49_SIGN and part["amount"] != 0]
  contributors: list[MeasureContributor] = [
    {
      "kind": "account",
      "account_number": part["account_number"],
      "name": names.get(part["account_number"], part["account_number"]),
      "amount": round_ore(_RUTA_49_SIGN[part["box"]] * part["amount"]),
      "ruta": part["box"].removeprefix("ruta"),
    }
    for part in parts
  ]
  problems = []
  lines: list[MeasureJournalLine] = []
  for part in parts:
    number, amount = part["account_number"], part["amount"]
    read, complete = await _vat_lines_for_account(ctx, start, end, number)
    lines.extend(read)
    if not complete:
      problems.append(f"account {number}: more than {VAT_LINE_PAGE * VAT_LINE_MAX_PAGES} lines, drill-down cut")
      continue
    credit_minus_debit = sum((line["credit"] - line["debit"] for line in read), _ZERO)
    net = credit_minus_debit if part["side"] == "credit" else -credit_minus_debit
    if not ties_out(net, round_ore(amount), len(read) + 1):
      problems.append(f"account {number}: lines {printed(round_ore(net))} vs ruta amount {printed(round_ore(amount))}")
  total = sum((c["amount"] for c in contributors), _ZERO)
  if not ties_out(total, value, len(contributors)):
    problems.append(f"contributors sum {printed(round_ore(total))} vs ruta 49 {printed(value)}")
  return MeasureBreakdown(contributors, {"kind": "journal_lines", "items": sort_lines(lines)}, problems)


VAT_PAYABLE = MeasureDefinition(
  id="vat_payable",
  name_sv="Moms att betala eller få tillbaka",
  name_en="VAT payable or refundable",
  definition="Ruta 49 of the momsdeklaration (SKV 4700) for one momsperiod: output VAT (rutor 10-12, 30-32, 60-62) minus deductible input VAT (ruta 48). Positive = VAT to pay to Skatteverket, negative = VAT to get back. Read from the ledger exactly as the VAT report reads it: momsredovisning verifikat and the closing entry are left out. Requires period_type, year and period (helårsmoms: year = the year the räkenskapsår ends).",
  definition_sv="Ruta 49 i momsdeklarationen (SKV 4700) för en momsperiod: utgående moms (rutor 10-12, 30-32, 60-62) minus avdragsgill ingående moms (ruta 48). Positivt belopp = moms att betala, negativt = moms att få tillbaka. Läses ur bokföringen precis som momsrapporten: momsredovisningar och bokslutsverifikatet ingår inte. Kräver period_type, year och period.",
  dimension="vat_period",
  equals={
    "report": "Momsdeklaration (SKV 4700)",
    "figure": "rutor.ruta49, same period_type/year/period",
    "v1_path": "/reports/vat-declaration",
    "mcp_tool": "gnubok_get_vat_report",
  },
  compute=_vat_payable,
  explain=_explain_vat_payable,
)
