"""Grundbok (port of src/lib/reports/journal-register.ts). BFL 5 kap 1 §, registreringsordning: every voucher in the order it was
registered, whole or a page at a time."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.journal_register_rpc import get_journal_register_page, get_journal_register_totals
from api.common.db_error import db_error
from api.money import js_round2, round_ore
from api.parties.collation import en_key
from api.reports.repository import ReportRepository
from api.reports.trial_balance import fetch_trial_balance_chart

_ZERO = Decimal(0)

JOURNAL_REGISTER_PAGE_SIZE = 200
"""Verifikat per grundbok page."""


async def generate_journal_register(session: AsyncSession, company_id: UUID | str, period_id: str) -> dict[str, Any]:
  """generateJournalRegister: {entries: [{voucher_series, voucher_number, date, description, source_type, status, lines:
  [{account_number, account_name, debit, credit}], total_debit, total_credit}], total_entries, total_debit, total_credit,
  period} of a fiscal period; empty for an unknown one.

  Unlike the huvudbok and the trial balance it includes every entry: the opening balance entry is a real voucher that belongs
  in registration order."""
  period = await ReportRepository(session).fiscal_period(company_id, period_id)
  if period is None:
    return _report([], {"start": "", "end": ""})
  window = {"start": period["period_start"], "end": period["period_end"]}

  def entries_of_period(q: EntryLinesQuery) -> EntryLinesQuery:
    return q.eq("company_id", str(company_id)).eq("fiscal_period_id", period_id).in_("status", ["posted", "reversed"])

  raw = await fetch_entry_lines(
    session,
    entry_columns="id, entry_date, voucher_number, voucher_series, description, source_type, status",
    line_columns="id, account_number, debit_amount, credit_amount, journal_entry_id",
    filter_entries=entries_of_period,
  )
  if not raw:
    return _report([], window)
  names = {a["account_number"]: a["account_name"] for a in await fetch_trial_balance_chart(session, company_id)}

  entries: dict[str, Mapping[str, Any]] = {}
  lines: dict[str, list[dict[str, Any]]] = {}
  for line in raw:
    entry_id, number = line["journal_entry_id"], line["account_number"]
    entries.setdefault(entry_id, line["journal_entries"])
    lines.setdefault(entry_id, []).append(
      {
        "account_number": number,
        "account_name": names.get(number) or f"Konto {number}",
        "debit": js_round2(line["debit_amount"] or _ZERO),
        "credit": js_round2(line["credit_amount"] or _ZERO),
      }
    )

  series_key = await en_key({e["voucher_series"] or "A" for e in entries.values()}, session)
  ordered = sorted(entries.items(), key=lambda item: (series_key(item[1]["voucher_series"] or "A"), item[1]["voucher_number"]))
  return _report([_entry(entry, lines[entry_id]) for entry_id, entry in ordered], window)


def _entry(entry: Mapping[str, Any], lines: list[dict[str, Any]]) -> dict[str, Any]:
  return {
    "voucher_series": entry["voucher_series"] or "A",
    "voucher_number": entry["voucher_number"],
    "date": str(entry["entry_date"]),
    "description": entry["description"] or "",
    "source_type": entry["source_type"] or "",
    "status": entry["status"],
    "lines": sorted(lines, key=lambda line: line["account_number"]),
    "total_debit": js_round2(sum((line["debit"] for line in lines), _ZERO)),
    "total_credit": js_round2(sum((line["credit"] for line in lines), _ZERO)),
  }


def _report(entries: list[dict[str, Any]], period: dict[str, str]) -> dict[str, Any]:
  return {
    "entries": entries,
    "total_entries": len(entries),
    "total_debit": js_round2(sum((e["total_debit"] for e in entries), _ZERO)),
    "total_credit": js_round2(sum((e["total_credit"] for e in entries), _ZERO)),
    "period": period,
  }


async def generate_journal_register_page(
  session: AsyncSession, company_id: UUID | str, period_id: UUID | str, *, after: Mapping[str, Any] | None = None, limit: int = JOURNAL_REGISTER_PAGE_SIZE
) -> dict[str, Any]:
  """generateJournalRegisterPage: {entries, next, totals?}: the entries generate_journal_register lists, a page at a time from
  `after` ({voucher_series, voucher_number, id}) on. `next` is the cursor of the following page, None when this one ends the
  period. The first page also carries the whole period's `totals`."""
  try:
    # One more than the page, to know whether another follows.
    rows = await get_journal_register_page(session, company_id, period_id, after=after, limit=limit + 1)
  except DBAPIError as error:
    raise db_error(error, "get_journal_register_page failed") from error
  names = {a["account_number"]: a["account_name"] for a in await fetch_trial_balance_chart(session, company_id)}
  shown = rows[:limit]
  last = shown[-1] if len(rows) > limit and shown else None
  page: dict[str, Any] = {
    "entries": [_page_entry(row, names) for row in shown],
    "next": {"voucher_series": last["voucher_series"], "voucher_number": last["voucher_number"], "id": last["id"]} if last else None,
  }
  if not after:
    try:
      totals = await get_journal_register_totals(session, company_id, period_id)
    except DBAPIError as error:
      raise db_error(error, "get_journal_register_totals failed") from error
    period = await ReportRepository(session).fiscal_period(company_id, str(period_id))
    page["totals"] = {
      "total_entries": totals["total_entries"],
      "total_debit": round_ore(totals["total_debit"]),
      "total_credit": round_ore(totals["total_credit"]),
      "period": {"start": period["period_start"], "end": period["period_end"]} if period else {"start": "", "end": ""},
    }
  return page


def _page_entry(row: Mapping[str, Any], names: Mapping[str, str]) -> dict[str, Any]:
  lines = [
    {
      "account_number": line["account_number"],
      "account_name": names.get(line["account_number"]) or f"Konto {line['account_number']}",
      "debit": round_ore(line["debit_amount"] or _ZERO),
      "credit": round_ore(line["credit_amount"] or _ZERO),
    }
    for line in row["lines"]
  ]
  return {
    "voucher_series": row["voucher_series"],
    "voucher_number": row["voucher_number"],
    "date": row["entry_date"],
    "description": row["description"] or "",
    "source_type": row["source_type"] or "",
    "status": row["status"],
    "lines": lines,
    "total_debit": round_ore(sum((line["debit"] for line in lines), _ZERO)),
    "total_credit": round_ore(sum((line["credit"] for line in lines), _ZERO)),
  }
