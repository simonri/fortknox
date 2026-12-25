"""Grundbok (port of src/lib/reports/journal-register.ts). BFL 5 kap 1 §, registreringsordning: every voucher in the order it was
registered. The view's page (generateJournalRegisterPage) comes with reports.api.05."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.money import js_round2
from api.parties.collation import en_key
from api.reports.repository import ReportRepository
from api.reports.trial_balance import fetch_trial_balance_chart

_ZERO = Decimal(0)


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
