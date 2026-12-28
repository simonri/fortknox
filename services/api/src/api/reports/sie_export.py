"""The SIE 4 export of a räkenskapsår (port of src/lib/reports/sie-export.ts): #RAR, dimensions, chart, opening and closing
balances of the year and the one before it, results before the resultatavslut, and every verifikat."""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.result_accounts import is_arets_resultat_account, is_resultatkonto
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines, fetch_lines_by_entry_ids
from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.closing import year_end_entries as closing
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import format_org_number_display
from api.common.js_error import js_slice
from api.common.js_json import js_key_order
from api.common.zod import js_trim
from api.companies import service as companies
from api.money import js_round2, round_ore
from api.parties.collation import sv_key
from api.reports.opening_balances import get_opening_balances
from api.reports.repository import ReportRepository
from api.reports.trial_balance import exclude_year_end_chain, fetch_year_end_entry_ids, generate_trial_balance
from api.sie import service as sie

log = structlog.get_logger()

type Balances = dict[str, Decimal]
"""Net debit per account number."""

_ZERO = Decimal(0)

# Dimension numbers SIE 4 reserves. They declare a #DIM for a number the exported lines reference and the registry lacks: an
# importer rejects a file with an undeclared one.
SIE_RESERVED_DIMENSIONS: dict[int, tuple[str, int | None]] = {
  1: ("Kostnadsställe", None),
  2: ("Kostnadsbärare", 1),
  6: ("Projekt", None),
  7: ("Anställd", None),
  8: ("Kund", None),
  9: ("Leverantör", None),
  10: ("Faktura", None),
}


def encode_sie_to_cp437(content: str) -> bytes:
  """encodeSIEToCP437: the text in the code page the SIE standard names (#FORMAT PC8); '?' for what it cannot carry."""
  return content.encode("cp437", "replace")


async def generate_sie_export(session: AsyncSession, company_id: UUID | str, options: Mapping[str, Any]) -> str:
  """generateSIEExport: a räkenskapsår as SIE 4 text. `options` is {fiscal_period_id, company_name, org_number,
  exclude_year_end_closing, program_name}, the last three optional."""

  async def export() -> str:
    return await _export(session, company_id, options)

  return await sie.with_sie_period_read(session, UUID(str(company_id)), "sie_export", export)


async def _export(session: AsyncSession, company_id: UUID | str, options: Mapping[str, Any]) -> str:
  period = await ReportRepository(session).fiscal_period(company_id, str(options["fiscal_period_id"]))
  if period is None:
    raise LookupError("Fiscal period not found")
  # Year -1 is the year ending the day before: the UB of one across a gap is not this year's IB.
  previous = await resolve_previous_fiscal_period(session, company_id, period)
  accounts = await _rows(
    session,
    "SELECT * FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND is_active ORDER BY account_number",
    {"c": str(company_id)},
  )
  entries = await _entries(session, company_id, period["id"], exclude_year_end_closing=bool(options.get("exclude_year_end_closing")))
  journal_lines = await fetch_lines_by_entry_ids(session, [entry["id"] for entry in entries], "*")
  lines_of: dict[str, list[dict[str, Any]]] = defaultdict(list)
  for line in journal_lines:
    lines_of[line["journal_entry_id"]].append(line)

  program = js_slice((options.get("program_name") or companies.get_branding().app_name).replace('"', "").replace("\r", " ").replace("\n", " "), 60)
  out = ["#FLAGGA 0", "#FORMAT PC8", "#SIETYP 4", f'#PROGRAM "{program}" "1.0"', f"#GEN {_sie_date(today_iso_stockholm())}"]
  if options.get("org_number"):
    out.append(f"#ORGNR {format_org_number_display(options['org_number'])}")
  out.append(f"#FNAMN {_quoted(options['company_name'])}")
  out.append(f"#RAR 0 {_sie_date(period['period_start'])} {_sie_date(period['period_end'])}")
  if previous:
    out.append(f"#RAR -1 {_sie_date(previous['period_start'])} {_sie_date(previous['period_end'])}")
  out += await _dimension_section(session, company_id, journal_lines)
  for account in accounts:
    out.append(f"#KONTO {account['account_number']} {_quoted(account['account_name'])}")
    if account["sru_code"]:
      out.append(f"#SRU {account['account_number']} {account['sru_code']}")

  opening, opening_entry_id = await _opening_balances(session, company_id, period)
  out += _records("IB", 0, opening)
  prior = await _prior_year(session, company_id, previous, accounts) if previous else None
  if prior:
    out += _records("IB", -1, prior[0])

  # The #IB records carry the opening balance entry already.
  entries = [entry for entry in entries if entry["id"] != opening_entry_id]
  movements = _net_per_account(line for entry in entries for line in lines_of[entry["id"]])
  # #RES is the result before the resultatavslut, for both years: after it every result account reads 0. #UB and #VER keep it.
  closing_ids: set[str] = set()
  if any(entry["entry_date"] == period["period_end"] and entry["status"] == "posted" for entry in entries):
    closing_ids = set(await _result_closing_entry_ids(session, company_id, period["id"]))
  result_closing = _net_of_closing_entries(lines_of[entry["id"]] for entry in entries if entry["id"] in closing_ids)
  closing_records, result_records = _closing_records(0, opening, movements, result_closing)
  prior_closing, prior_result = _closing_records(-1, *prior) if prior else ([], [])
  # The record order SIE 4 prescribes: #IB, #UB, #RES, then #VER.
  out += [*closing_records, *prior_closing, *result_records, *prior_result]

  for entry in entries:
    entry_date = _sie_date(entry["entry_date"])
    out.append(f'#VER "{entry["voucher_series"] or "A"}" {entry["voucher_number"]} {entry_date} {_quoted(entry["description"])}')
    out.append("{")
    for line in lines_of[entry["id"]]:
      debit, credit = _amount(line["debit_amount"]), _amount(line["credit_amount"])
      objects = " ".join(f"{dim_no} {_quoted(code)}" for dim_no, code in _line_dimensions(line["dimensions"]))
      description = f" {_quoted(line['line_description'])}" if line["line_description"] else ""
      out.append(f"\t#TRANS {line['account_number']} {{{objects}}} {_format_amount(debit if debit > 0 else -credit)} {entry_date}{description}")
    out.append("}")
  return "\r\n".join(out) + "\r\n"


async def _rows(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


async def _entries(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, *, exclude_year_end_closing: bool) -> list[dict[str, Any]]:
  """The year's posted and reversed verifikat. exclude_year_end_closing leaves out what the trial balance's
  'exclude-all-year-end' does: the bokslut entries with the storno and correction of a reversed one."""
  query = EntryLinesQuery("journal_entries").eq("company_id", company_id).eq("fiscal_period_id", fiscal_period_id).in_("status", ["posted", "reversed"])
  if exclude_year_end_closing:
    query = exclude_year_end_chain(query, await fetch_year_end_entry_ids(session, company_id, fiscal_period_id))
  return await _rows(
    session,
    f"""
      SELECT id::text AS id, entry_date::text AS entry_date, voucher_series, voucher_number, description, status
      FROM journal_entries WHERE {query.condition()} ORDER BY voucher_series, voucher_number
    """,
    query.params,
  )


async def _opening_balances(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any]) -> tuple[Balances, str | None]:
  """The year's non-zero IB per account, and the entry it was booked by, if one."""
  opening = await get_opening_balances(session, company_id, period)
  balances = {account: js_round2(sums["debit"] - sums["credit"]) for account, sums in opening["balances"].items()}
  return {account: amount for account, amount in balances.items() if amount != 0}, opening["obEntryId"]


async def _prior_year(
  session: AsyncSession, company_id: UUID | str, previous: Mapping[str, Any], chart: Sequence[Mapping[str, Any]]
) -> tuple[Balances, Balances, Balances]:
  """computePriorYearBalances: the previous year's IB, its movements (closing included, so #UB -1 is what the next year opened
  from) and the net of its resultatavslut. exclude_year_end_closing never applies: that year's closing is part of #IB 0."""
  opening, _ = await _opening_balances(session, company_id, previous)
  balance = await generate_trial_balance(session, company_id, previous["id"], closing_entry="include", chart=chart)
  movements = {
    row["account_number"]: round_ore(row["period_debit"] - row["period_credit"])
    for row in balance["rows"]
    if row["period_debit"] != 0 or row["period_credit"] != 0
  }
  closing_ids = [i for i in await _result_closing_entry_ids(session, company_id, previous["id"]) if i != previous["opening_balance_entry_id"]]
  lines_of: dict[str, list[dict[str, Any]]] = defaultdict(list)
  if closing_ids:
    for line in await fetch_entry_lines(
      session,
      line_columns="account_number, debit_amount, credit_amount",
      filter_entries=lambda q: (
        q.eq("company_id", company_id).eq("fiscal_period_id", previous["id"]).in_("status", ["posted", "reversed"]).in_("id", closing_ids)
      ),
      attach_entries_as=None,
    ):
      lines_of[line["journal_entry_id"]].append(line)
  return opening, movements, _net_of_closing_entries(lines_of.values())


async def _result_closing_entry_ids(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> list[str]:
  return [str(i) for i in await closing.result_closing_entry_ids(session, company_id, fiscal_period_id)]


def _net_of_closing_entries(closing_entries: Iterable[Sequence[Mapping[str, Any]]]) -> Balances:
  """netOfClosingEntries: the net per account of the resultatavslut #RES is read before. Only a verifikat booking a result
  account outside årets resultat (8990-8999) counts: Dr 8999 / Cr 2099 alone is the year's result booked the BAS way, and 8999
  is the balance a receiver reads from #RES (crm#1869)."""
  return _net_per_account(
    line
    for lines in closing_entries
    if any(is_resultatkonto(line["account_number"]) and not is_arets_resultat_account(line["account_number"]) for line in lines)
    for line in lines
  )


def _net_per_account(lines: Iterable[Mapping[str, Any]]) -> Balances:
  net: Balances = defaultdict(lambda: _ZERO)
  for line in lines:
    net[line["account_number"]] = round_ore(net[line["account_number"]] + _amount(line["debit_amount"]) - _amount(line["credit_amount"]))
  return dict(net)


def _closing_records(year: int, opening: Balances, movements: Balances, result_closing: Balances) -> tuple[list[str], list[str]]:
  """#UB of the balance accounts (IB plus movements) and #RES of the result accounts (movements before the resultatavslut)."""
  balances: Balances = {}
  results: Balances = {}
  for account in sorted({*opening, *movements}):
    movement = movements.get(account, _ZERO)
    if int(account[0]) <= 2:
      balances[account] = js_round2(opening.get(account, _ZERO) + movement)
    else:
      results[account] = round_ore(movement - result_closing.get(account, _ZERO))
  return _records("UB", year, balances), _records("RES", year, results)


def _records(tag: str, year: int, balances: Balances) -> list[str]:
  return [f"#{tag} {year} {account} {_format_amount(amount)}" for account, amount in balances.items()]


def _amount(value: Any) -> Decimal:
  return _ZERO if value is None else Decimal(str(value))


def _format_amount(amount: Decimal) -> str:
  return f"{js_round2(amount) + 0:.2f}"


def _sie_date(iso: str) -> str:
  return iso.replace("-", "")


def _quoted(value: str) -> str:
  """escapeQuotes in its quotes. SIE is one record per line, so a line break inside a text becomes a space; a literal
  backslash and quotation mark get the backslash the parser (api.sie) takes off again."""
  one_line = re.sub(r"[\r\n]+", " ", value)
  return '"' + one_line.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _line_dimensions(dimensions: Any) -> list[tuple[int, str]]:
  """lineDimensionEntries: a line's {"1": "KS01", "6": "P001"} as (number, code) by number. Keys that are no number and blank
  codes are skipped, and '01' and '1' are one dimension, the last written winning."""
  if not isinstance(dimensions, dict):
    return []
  codes: dict[int, str] = {}
  for key in js_key_order(dimensions):
    code = js_trim(dimensions[key]) if isinstance(dimensions[key], str) else ""
    if re.fullmatch(r"[0-9]+", key) and int(key) >= 1 and code:
      codes[int(key)] = code
  return sorted(codes.items())


async def _dimension_section(session: AsyncSession, company_id: UUID | str, journal_lines: Sequence[Mapping[str, Any]]) -> list[str]:
  """buildDimensionSection: #DIM, #UNDERDIM and #OBJEKT for every dimension with a value or a reference. Archived ones count:
  Visma rejects a file whose #TRANS names an undeclared #OBJEKT, so a code or number the registry lacks is declared with a
  placeholder name. Dimensions nobody used are left out."""
  params = {"c": str(company_id)}
  registry = {
    row["sie_dim_no"]: (row["name"], row["parent_sie_dim_no"])
    for row in await _rows(
      session, "SELECT sie_dim_no, parent_sie_dim_no, name FROM dimensions WHERE company_id = CAST(:c AS uuid) ORDER BY sie_dim_no", params
    )
  }
  names: dict[int, dict[str, str]] = defaultdict(dict)
  for row in await _rows(
    session,
    """
      SELECT d.sie_dim_no, v.code, v.name FROM dimension_values v
      JOIN dimensions d ON d.id = v.dimension_id AND d.company_id = v.company_id
      WHERE v.company_id = CAST(:c AS uuid) ORDER BY v.dimension_id, v.code
    """,
    params,
  ):
    names[row["sie_dim_no"]].setdefault(row["code"], row["name"])
  codes: dict[int, set[str]] = defaultdict(set, {dim_no: set(values) for dim_no, values in names.items()})
  for line in journal_lines:
    for dim_no, code in _line_dimensions(line["dimensions"]):
      codes[dim_no].add(code)

  def declared(dim_no: int) -> tuple[str, int | None]:
    return registry.get(dim_no) or SIE_RESERVED_DIMENSIONS.get(dim_no) or (f"Dimension {dim_no}", None)

  emitted, pending = set(codes), list(codes)
  while pending:
    parent = declared(pending.pop())[1]
    if parent is not None and parent not in emitted:
      emitted.add(parent)
      pending.append(parent)
  numbers = sorted(emitted)

  # Every #DIM before every #UNDERDIM: a child may have a lower number than its parent, which must be declared first.
  out = [f"#DIM {dim_no} {_quoted(declared(dim_no)[0])}" for dim_no in numbers if declared(dim_no)[1] is None]
  out += [f"#UNDERDIM {dim_no} {_quoted(declared(dim_no)[0])} {declared(dim_no)[1]}" for dim_no in numbers if declared(dim_no)[1] is not None]
  collated = await sv_key((code for found in codes.values() for code in found), session)
  orphans: list[dict[str, Any]] = []
  for dim_no in numbers:
    for code in sorted(codes.get(dim_no, ()), key=lambda code: (collated(code), code)):
      if code not in names.get(dim_no, {}):
        orphans.append({"dimNo": dim_no, "code": code})
      out.append(f"#OBJEKT {dim_no} {_quoted(code)} {_quoted(names.get(dim_no, {}).get(code, code))}")
  synthesized = [dim_no for dim_no in numbers if dim_no not in registry and dim_no not in SIE_RESERVED_DIMENSIONS]
  if orphans or synthesized:
    log.warning("SIE export synthesized placeholder dimension declarations", orphanObjects=orphans, synthesizedDimNos=synthesized)
  return out
