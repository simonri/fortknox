"""Adding a file's new verifikat to a year already imported (issue #108; port of src/lib/import/sie-append.ts).

A company that switches system mid-year keeps booking the last weeks in the old one, and a card provider, payroll or POS
system exports its own verifikat for a year that is already imported. The append is an import batch of its own beside the
year's import (its base), written by the same job and writer, so the numbers continue in each series and no posted entry is
touched. It is undone alone; the base cannot be undone or replaced while an append is live.

Each voucher of the file gets one verdict from the books (sie_append_plan):

- present: the same source series and number with the same content. Skipped.
- conflict: the same series and number with other content. The whole append is refused: a booked verifikat is never changed.
- possible_duplicate: no source number to match, but a posted verifikat of the same day with the same lines. Skipped unless
  the user includes it.
- new: added.

Refused as a whole besides: an #IB other than what the year opens on, a new voucher that does not balance to the öre (no
öresutjämning: a top-up must match its source) or uses an unmapped account, and one dated in a closed or locked year or
behind the company's lock date. #UB and #RES are never booked. A filed VAT period that gets new vouchers, and year-end
vouchers while the next year has a posted IB, only warn.

The rule runs in the preview, at submission and in the job's preparation per group of vouchers, which decides what is
written: the books can change in between."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.result_accounts import is_year_end_account
from api.accounts.ops import attempt
from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.bookkeeping.period_status import resolve_period_lock_for_date
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_json import js_number
from api.companies.entity_type import resolve_company_entity_type, result_closing_accounts
from api.money import round_ore, to_double
from api.parties.collation import sv_key
from api.parties.rows import json_rows
from api.sie import continuity
from api.sie.account_mapper import mappings_to_map
from api.sie.effective_balances import get_effective_opening_balances
from api.sie.import_fiscal_year import closed_period_refusal
from api.sie.job_rpc import INVALID, Id, as_json, uid
from api.sie.voucher_preparation import prepare_sie_vouchers
from api.vat.filed_period_for_date import distinct_filed_vat_periods, filed_vat_periods_of_dates

_LIST_LIMIT: Final = 500
_DETAILS_LIMIT: Final = 200
_NAMED_LIMIT: Final = 10
_PREVIEW_IMPORT_ID: Final = "00000000-0000-0000-0000-000000000000"
"""The batch of a preview's entries. The content hash leaves it out."""
_PLAN_REQUEST_BYTES: Final = 900_000
"""One request to the books, below the job's 1 MB chunk."""
_PLAN_REQUEST_ENTRIES: Final = 1_000

type Verdicts = Mapping[int, Mapping[str, Any]]
"""By sourceOrdinal, `{sourceOrdinal, verdict, entryId, voucher}`: `voucher` is the booked verifikat matched ("A12")."""


@dataclass(frozen=True, slots=True)
class SIEAppendRefusal:
  """`message` is a finished Swedish sentence naming what is in the way."""

  code: str
  message: str
  details: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SIEAppendGroupResult:
  entries: list[dict[str, Any]]
  """The entries to book."""
  present: int
  possible_duplicates_skipped: int
  possible_duplicates_included: int
  conflicts: list[dict[str, Any]]
  invalid: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class SIEAppendPlan:
  """planSIEAppend's plan. The submission reads the first three; the rest, dicts under their TS keys, is what the preview
  shows."""

  fiscal_period_id: str | None
  base_import_id: str | None
  refusal: SIEAppendRefusal | None
  fiscal_year: dict[str, str] | None = None
  counts: dict[str, int] = field(default_factory=dict)
  """total, present, conflicts, possibleDuplicates, new, toAdd."""
  vouchers: list[dict[str, Any]] = field(default_factory=list)
  """Every voucher that is not already booked, in file order (at most 500): `{sourceOrdinal, sourceId, date, description,
  amount, verdict, series, matchedVoucher, yearEnd}`."""
  vouchers_truncated: bool = False
  series: list[dict[str, Any]] = field(default_factory=list)
  """`{source, target, exists, vouchers}` per series of what is added; `exists` when the year already uses `source`."""
  year_series: list[str] = field(default_factory=list)
  """The series the year already uses: where a new series can be mapped to."""
  warnings: list[str] = field(default_factory=list)

  def to_json(self) -> dict[str, Any]:
    refusal = self.refusal
    return {
      "fiscalPeriodId": self.fiscal_period_id,
      "baseImportId": self.base_import_id,
      "fiscalYear": self.fiscal_year,
      "counts": self.counts,
      "vouchers": self.vouchers,
      "vouchersTruncated": self.vouchers_truncated,
      "series": self.series,
      "yearSeries": self.year_series,
      "warnings": self.warnings,
      "refusal": {"code": refusal.code, "message": refusal.message, "details": refusal.details} if refusal else None,
    }


# ── The verdicts ─────────────────────────────────────────────────────

_APPEND_PLAN: Final = r"""
  WITH src AS (
    SELECT x.ord, x.e, (x.e->>'sourceOrdinal')::integer AS ordinal,
      nullif(x.e->>'sourceSeries', '') AS source_series,
      CASE WHEN x.e->>'sourceNumber' ~ '^-?[0-9]{1,9}$' THEN (x.e->>'sourceNumber')::integer END AS source_number,
      (x.e->>'date')::date AS entry_date,
      (SELECT string_agg(f, ',' ORDER BY f) FROM (
        SELECT (l->>'account_number') || ':' || round(coalesce((l->>'debit_amount')::numeric, 0), 2)::text || ':'
          || round(coalesce((l->>'credit_amount')::numeric, 0), 2)::text AS f
        FROM jsonb_array_elements(x.e->'lines') l
        WHERE round(coalesce((l->>'debit_amount')::numeric, 0), 2) <> 0
           OR round(coalesce((l->>'credit_amount')::numeric, 0), 2) <> 0) lf) AS fingerprint
    FROM jsonb_array_elements(CAST(:entries AS jsonb)) WITH ORDINALITY x(e, ord)
  ), ref AS (
    SELECT s.ord, j.id, coalesce(j.voucher_series, '') || coalesce(j.voucher_number::text, '') AS voucher,
      j.voucher_number,
      j.source_content_hash IN (
        encode(extensions.digest(((s.e - 'sieImportId' - 'sourceOrdinal' - 'numberGap')
          || jsonb_build_object('series', j.voucher_series))::text, 'sha256'), 'hex'),
        encode(extensions.digest(((s.e - 'sieImportId' - 'sourceOrdinal')
          || jsonb_build_object('series', j.voucher_series))::text, 'sha256'), 'hex')) AS same
    FROM src s
    JOIN journal_entries j ON j.company_id = :c AND j.fiscal_period_id = :p
      AND j.status = 'posted' AND j.source_voucher_number = s.source_number
      AND j.source_voucher_series IS NOT DISTINCT FROM s.source_series
    JOIN sie_imports b ON b.id = j.import_batch_id AND b.company_id = :c
      AND (b.migration_documentation->>'sourceSystem') IS NOT DISTINCT FROM CAST(:program AS text)
    WHERE s.source_number IS NOT NULL
  ), ref_verdict AS (
    SELECT ord, bool_or(same) AS any_same,
      (array_agg(id ORDER BY same DESC, voucher_number))[1] AS entry_id,
      (array_agg(voucher ORDER BY same DESC, voucher_number))[1] AS voucher
    FROM ref GROUP BY ord
  ), unmatched AS (
    SELECT s.* FROM src s
    WHERE s.fingerprint IS NOT NULL AND NOT EXISTS (SELECT 1 FROM ref_verdict r WHERE r.ord = s.ord)
  ), booked AS (
    -- Each posted entry on a date an unmatched voucher carries, fingerprinted once.
    SELECT j.id, j.entry_date, j.voucher_series, j.voucher_number,
      (SELECT string_agg(f, ',' ORDER BY f) FROM (
        SELECT l.account_number || ':' || round(l.debit_amount, 2)::text || ':' || round(l.credit_amount, 2)::text AS f
        FROM journal_entry_lines l
        WHERE l.journal_entry_id = j.id AND (round(l.debit_amount, 2) <> 0 OR round(l.credit_amount, 2) <> 0)) jf) AS fingerprint
    FROM journal_entries j
    WHERE j.company_id = :c AND j.fiscal_period_id = :p AND j.status = 'posted'
      AND j.source_type <> 'storno' AND j.entry_date IN (SELECT DISTINCT entry_date FROM unmatched)
  ), dup AS (
    SELECT DISTINCT ON (u.ord) u.ord, b.id AS entry_id,
      coalesce(b.voucher_series, '') || coalesce(b.voucher_number::text, '') AS voucher
    FROM unmatched u JOIN booked b ON b.entry_date = u.entry_date AND b.fingerprint = u.fingerprint
    ORDER BY u.ord, b.voucher_series, b.voucher_number
  )
  SELECT coalesce(jsonb_agg(jsonb_build_object(
      'sourceOrdinal', s.ordinal,
      'verdict', CASE WHEN r.ord IS NOT NULL THEN CASE WHEN r.any_same THEN 'present' ELSE 'conflict' END
                      WHEN d.ord IS NOT NULL THEN 'possible_duplicate' ELSE 'new' END,
      'entryId', coalesce(r.entry_id, d.entry_id),
      'voucher', coalesce(r.voucher, d.voucher)) ORDER BY s.ord), '[]'::jsonb)
    FROM src s LEFT JOIN ref_verdict r ON r.ord = s.ord LEFT JOIN dup d ON d.ord = s.ord
"""


@as_rpc_error
async def sie_append_plan(session: AsyncSession, company_id: Id, period_id: Id, source_program: str | None, entries: Sequence[Mapping[str, Any]]) -> Any:
  """`sie_append_plan` (db_objects: python_service): each prepared entry's verdict, in order. A source number counts only
  within the batches of the same program. An entry's content is its hash without the batch, its place in the file and its
  number gap, in whatever series it was booked; a hash stored before gaps were left out of it matches too (crm#1599)."""
  company, period = uid(company_id), uid(period_id)
  member = "SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(:c)"
  if not await session.scalar(text(member), {"c": company}):
    raise RpcError(f"unauthorized: caller is not a member of company {company}", "42501")
  if not isinstance(entries, list):
    raise RpcError("p_entries must be a JSON array", INVALID)
  if await session.scalar(text("SELECT 1 FROM fiscal_periods WHERE id = :p AND company_id = :c"), {"p": period, "c": company}) is None:
    raise RpcError("Fiscal period not found", "P0002")
  return await session.scalar(text(_APPEND_PLAN), {"c": company, "p": period, "program": source_program, "entries": as_json(entries)})


def _requests(entries: Iterable[dict[str, Any]]) -> Iterable[list[dict[str, Any]]]:
  batch: list[dict[str, Any]] = []
  size = 2
  for entry in entries:
    entry_size = len(as_json(entry).encode("utf-8", "replace")) + 1
    if batch and (size + entry_size > _PLAN_REQUEST_BYTES or len(batch) >= _PLAN_REQUEST_ENTRIES):
      yield batch
      batch, size = [], 2
    batch.append(entry)
    size += entry_size
  if batch:
    yield batch


async def read_sie_append_verdicts(
  session: AsyncSession, company_id: UUID | str, period_id: UUID | str, source_program: str | None, entries: Sequence[dict[str, Any]]
) -> dict[int, dict[str, Any]]:
  """readSIEAppendVerdicts: the entries' verdicts, read from the books in bounded requests."""
  verdicts: dict[int, dict[str, Any]] = {}
  for batch in _requests(entries):
    try:
      rows = await sie_append_plan(session, company_id, period_id, source_program, batch)
    except RpcError as error:
      raise RuntimeError(f"SIE append plan failed: {error.message}") from error
    verdicts.update((row["sourceOrdinal"], row) for row in rows)
  return verdicts


def append_voucher_imbalance(voucher: Mapping[str, Any], account_map: Mapping[str, str]) -> Decimal:
  """appendVoucherImbalance: the file voucher's own balance, mapped lines only."""
  total = Decimal(0)
  for line in voucher["lines"]:
    if account_map.get(line["account"]):
      total = round_ore(to_double(total) + to_double(round_ore(line["amount"])))
  return total


def select_sie_append_entries(
  entries: Sequence[dict[str, Any]],
  verdicts: Verdicts,
  voucher_at: Callable[[int], Mapping[str, Any]],
  account_map: Mapping[str, str],
  options: Mapping[str, Any],
) -> SIEAppendGroupResult:
  """selectSIEAppendEntries: what one group of prepared entries contributes: the verdicts applied, the strict balance checked
  on what would be written, the series map applied. `voucher_at` gives the source voucher of an entry's ordinal. Pure; the
  job refuses on conflicts and invalid vouchers.

  An append holds no numbers for skipped vouchers (crm#1599), so `numberGap` is left out: its numbers continue the year's
  series, and a skipped voucher may be one the books already hold. A hold could document a booked voucher as never booked."""
  chosen: list[dict[str, Any]] = []
  conflicts: list[dict[str, Any]] = []
  invalid: list[dict[str, Any]] = []
  present = skipped = included = 0
  series_map = options.get("seriesMap") or {}
  for entry in entries:
    verdict = verdicts.get(entry["sourceOrdinal"])
    if verdict is None:
      raise RuntimeError(f"SIE append plan has no verdict for {entry['sourceId']}")
    if verdict["verdict"] == "present":
      present += 1
      continue
    if verdict["verdict"] == "conflict":
      conflicts.append({"sourceId": entry["sourceId"], "voucher": verdict["voucher"]})
      continue
    if verdict["verdict"] == "possible_duplicate":
      if not options.get("includePossibleDuplicates"):
        skipped += 1
        continue
      included += 1
    if append_voucher_imbalance(voucher_at(entry["sourceOrdinal"]), account_map) != 0:
      invalid.append({"sourceId": entry["sourceId"], "reason": "unbalanced"})
      continue
    appended = {key: value for key, value in entry.items() if key != "numberGap"}
    chosen.append({**appended, "series": series_map.get(entry["series"]) or entry["series"]})
  return SIEAppendGroupResult(chosen, present, skipped, included, conflicts, invalid)


_INVALID_SKIPS: Final = {"unmapped": "unmapped", "unbalanced": "unbalanced", "single_line": "unbalanced"}


def invalid_skipped_vouchers(skipped: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """invalidSkippedVouchers: the skipped vouchers an append cannot leave out: an unmapped account or an unbalanced one."""
  return [{"sourceId": voucher["voucherId"], "reason": reason} for voucher in skipped if (reason := _INVALID_SKIPS.get(voucher["reason"]))]


# ── The refusals ─────────────────────────────────────────────────────


def _named(refs: Sequence[str]) -> str:
  shown = ", ".join(refs[:_NAMED_LIMIT])
  return f"{shown} och {len(refs) - _NAMED_LIMIT} till" if len(refs) > _NAMED_LIMIT else shown


def append_conflict_refusal(conflicts: Sequence[Mapping[str, Any]]) -> SIEAppendRefusal:
  refs = [f"{c['sourceId']} (bokförd som {c['voucher']})" if c["voucher"] and c["voucher"] != c["sourceId"] else c["sourceId"] for c in conflicts]
  return SIEAppendRefusal(
    "SIE_IMPORT_APPEND_CONFLICT",
    f"{len(conflicts)} av filens verifikationer har samma nummer som bokförda verifikationer men annat innehåll: {_named(refs)}. "
    + "En påfyllnad lägger bara till nya verifikationer och ändrar aldrig bokförda. Är filen den rätta: ersätt räkenskapsårets import i stället.",
    {"conflicts": list(conflicts[:_DETAILS_LIMIT])},
  )


def append_invalid_refusal(invalid: Sequence[Mapping[str, Any]]) -> SIEAppendRefusal:
  unmapped = [voucher["sourceId"] for voucher in invalid if voucher["reason"] == "unmapped"]
  unbalanced = [voucher["sourceId"] for voucher in invalid if voucher["reason"] == "unbalanced"]
  sentences = [
    *([f"{len(unbalanced)} nya verifikationer balanserar inte på öret: {_named(unbalanced)}."] if unbalanced else []),
    *([f"{len(unmapped)} nya verifikationer har konton utan mappning: {_named(unmapped)}."] if unmapped else []),
    "En påfyllnad bokför verifikationerna exakt som i källsystemet. Rätta dem där eller mappa kontona, och försök igen.",
  ]
  return SIEAppendRefusal("SIE_IMPORT_APPEND_INVALID_VOUCHERS", " ".join(sentences), {"vouchers": list(invalid[:_DETAILS_LIMIT])})


def append_nothing_new_refusal(present: int, skipped_duplicates: int) -> SIEAppendRefusal:
  message = (
    f"Filen innehåller inga nya verifikationer: {present} är redan bokförda och {skipped_duplicates} ser ut som dubbletter av bokförda. "
    + "Ta med de möjliga dubbletterna om de ska bokföras."
    if skipped_duplicates
    else f"Filen innehåller inga nya verifikationer: alla {present} är redan bokförda."
  )
  return SIEAppendRefusal("SIE_IMPORT_APPEND_NOTHING_NEW", message, {"present": present, "possible_duplicates": skipped_duplicates})


def _opening_balance_refusal(differences: Sequence[continuity.OpeningBalanceDifference]) -> SIEAppendRefusal:
  accounts = [f"{row['account']} (filen {js_number(to_double(row['file']))}, bokfört {js_number(to_double(row['books']))})" for row in differences]
  return SIEAppendRefusal(
    "SIE_IMPORT_APPEND_OPENING_BALANCE_DIFFERS",
    f"Filens ingående balans skiljer sig från räkenskapsårets bokförda på {len(differences)} konton: {_named(accounts)}. "
    + "En påfyllnad kan inte ändra ingående balansen. Är filen den rätta: rätta ingående balansen eller ersätt räkenskapsårets import.",
    {"differences": list(differences[:_DETAILS_LIMIT])},
  )


def _lock_date_refusal(locked_through: str, first: str) -> SIEAppendRefusal:
  return SIEAppendRefusal(
    "SIE_IMPORT_PERIOD_LOCKED",
    f"Bokföringen är låst t.o.m. {locked_through}, och filens första nya verifikation är daterad {first}. "
    + "Lås upp under Inställningar > Bokföring (Bokföring låst t.o.m.) och försök igen. Lås bokföringen igen när verifikationerna är tillagda.",
    {"locked_through": locked_through, "first_voucher_date": first},
  )


def _empty_plan(refusal: SIEAppendRefusal, **fields: Any) -> SIEAppendPlan:
  counts = {"total": 0, "present": 0, "conflicts": 0, "possibleDuplicates": 0, "new": 0, "toAdd": 0}
  return SIEAppendPlan(**{"fiscal_period_id": None, "base_import_id": None, "refusal": refusal, "counts": counts, **fields})


# ── The year an append adds to ───────────────────────────────────────

_PERIOD_COLUMNS: Final = "id, name, period_start, period_end, is_closed, locked_at, closed_externally, closing_entry_id"
_APPEND_BASE: Final = "job_kind = 'import' AND job_state = 'completed' AND base_import_id IS NULL"
"""whereSIEAppendBase: a durable import that completed, never an append itself."""


async def _rows(session: AsyncSession, statement: str, **params: Any) -> list[dict[str, Any]]:
  found = await attempt(session, statement, params)
  if found.error is not None:
    raise found.error
  return json_rows(found)


async def _find_base(session: AsyncSession, company_id: UUID | str, period_id: str) -> str | None:
  """findSIEAppendBase: the year's newest completed import."""
  found = await _rows(
    session,
    f"SELECT id FROM sie_imports WHERE company_id = :c AND fiscal_period_id = :p AND {_APPEND_BASE} ORDER BY created_at DESC LIMIT 1",
    c=company_id,
    p=period_id,
  )
  return found[0]["id"] if found else None


@dataclass(frozen=True, slots=True)
class SIEAppendYear:
  fiscal_period_id: str
  name: str
  start: str
  end: str
  base_import_id: str
  source_year: dict[str, str] | None
  """`{start, end}` of the file the base imported (its #RAR), which the source system exports by; None when the import did
  not record it."""


async def appendable_sie_years(session: AsyncSession, company_id: UUID | str, program: str) -> list[SIEAppendYear]:
  """appendableSIEYears: the fiscal years a top-up of files from `program` (a file's #PROGRAM, as the import recorded it) can
  add vouchers to, oldest first: each whose base, its newest import, came from that program, and that is neither closed nor
  locked. The plan matches source numbers within one program, so every voucher of another's year would read as new. The
  company's lock date is the plan's to check."""
  newest = await _rows(
    session,
    f"""SELECT DISTINCT ON (fiscal_period_id) id, fiscal_period_id, migration_documentation->>'sourceSystem' AS program,
               migration_documentation->'fiscalYear' AS source_year
          FROM sie_imports WHERE company_id = :c AND fiscal_period_id IS NOT NULL AND {_APPEND_BASE}
         ORDER BY fiscal_period_id, created_at DESC, id""",
    c=company_id,
  )
  bases = {base["fiscal_period_id"]: base for base in newest if base["program"] == program}
  if not bases:
    return []
  periods = await _rows(
    session,
    f"SELECT {_PERIOD_COLUMNS} FROM fiscal_periods WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) ORDER BY period_start",
    c=company_id,
    ids=list(bases),
  )
  return [
    SIEAppendYear(
      period["id"], period["name"], period["period_start"], period["period_end"], bases[period["id"]]["id"], _source_year(bases[period["id"]]["source_year"])
    )
    for period in periods
    if not closed_period_refusal(period)
  ]


def _source_year(recorded: Any) -> dict[str, str] | None:
  year = recorded if isinstance(recorded, dict) else {}
  start, end = year.get("start"), year.get("end")
  if isinstance(start, str) and isinstance(end, str) and is_iso_date_shaped(start) and is_iso_date_shaped(end):
    return {"start": start, "end": end}
  return None


async def _has_legacy_import(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any]) -> bool:
  """hasLegacyImportInPlace (crm#1816): the year holds an import from before durable jobs that stands in the books. It is no
  base: its verifikat carry no batch, so the books cannot tell which of the file's vouchers it booked."""
  found = await _rows(
    session,
    f"""SELECT id FROM sie_imports WHERE company_id = :c AND {SIE_IMPORT_IN_PLACE_SQL} AND job_state IS NULL AND base_import_id IS NULL
         AND fiscal_year_start <= CAST(CAST(:e AS text) AS date) AND fiscal_year_end >= CAST(CAST(:s AS text) AS date) LIMIT 1""",
    c=company_id,
    s=period["period_start"],
    e=period["period_end"],
  )
  return bool(found)


async def _missing_base_plan(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any], fiscal_year: dict[str, str]) -> SIEAppendPlan:
  details = {"fiscal_period_id": period["id"]}
  if await _has_legacy_import(session, company_id, period):
    # Not "importera som en vanlig import": the year is imported, and the wizard offers a verifikat-only file nothing else.
    details["reason"] = "legacy_import"
    message = (
      f"Räkenskapsåret {period['name']} importerades med en äldre import, som inte kan fyllas på med verifikationer från en fil. "
      + "Bokför filens verifikationer manuellt under Bokföring > Ny verifikation, eller kontakta supporten så hjälper vi dig."
    )
  else:
    message = f"Räkenskapsåret {period['name']} har ingen färdig SIE-import att lägga till verifikationer i. Importera filen som en vanlig import."
  return _empty_plan(SIEAppendRefusal("SIE_IMPORT_APPEND_NO_BASE", message, details), fiscal_period_id=period["id"], fiscal_year=fiscal_year)


# ── The plan ─────────────────────────────────────────────────────────


async def plan_sie_append(
  session: AsyncSession, company_id: UUID | str, parsed: Mapping[str, Any], mappings: Sequence[Mapping[str, Any]], options: Mapping[str, Any]
) -> SIEAppendPlan:
  """planSIEAppend: the verdict, read-only, on adding `parsed`, which carries its fiscal year (resolve_sie_fiscal_year), to the
  year it belongs to. `options`: includePossibleDuplicates, voucherSeries (for a voucher the file gives none, default B, as
  in a first import) and seriesMap, keyed by the series a voucher would be booked in."""
  start, end = parsed["stats"].get("fiscalYearStart"), parsed["stats"].get("fiscalYearEnd")
  if not start or not end:
    return _empty_plan(SIEAppendRefusal("SIE_IMPORT_APPEND_NO_BASE", "SIE-filen saknar räkenskapsår.", {}))
  periods = await _rows(
    session,
    f"SELECT {_PERIOD_COLUMNS} FROM fiscal_periods WHERE company_id = :c AND period_start <= CAST(CAST(:s AS text) AS date) "
    + "AND period_end >= CAST(CAST(:e AS text) AS date) LIMIT 1",
    c=company_id,
    s=start,
    e=end,
  )
  if not periods:
    message = f"Det finns inget räkenskapsår för {start} till {end} att lägga till verifikationer i. Importera filen som en vanlig import."
    return _empty_plan(SIEAppendRefusal("SIE_IMPORT_APPEND_NO_BASE", message, {}))
  period = periods[0]
  fiscal_year = {"start": period["period_start"], "end": period["period_end"]}
  base_import_id = await _find_base(session, company_id, period["id"])
  if base_import_id is None:
    return await _missing_base_plan(session, company_id, period, fiscal_year)
  closed = closed_period_refusal(period)
  if closed:
    locked = SIEAppendRefusal("SIE_IMPORT_PERIOD_LOCKED", closed, {"fiscal_period_id": period["id"]})
    return _empty_plan(locked, fiscal_period_id=period["id"], base_import_id=base_import_id, fiscal_year=fiscal_year)

  account_map = mappings_to_map(mappings)
  chart = await _rows(session, "SELECT id, account_number FROM chart_of_accounts WHERE company_id = :c", c=company_id)
  account_ids = {row["account_number"]: row["id"] for row in chart}
  default_series = options.get("voucherSeries")
  prepared = prepare_sie_vouchers(
    parsed, account_map, "B" if default_series is None else default_series, _PREVIEW_IMPORT_ID, start_ordinal=0, account_ids=account_ids
  )
  entries = prepared["preparedEntries"]
  verdicts = await read_sie_append_verdicts(session, company_id, period["id"], parsed["header"].get("program"), entries)
  selected = select_sie_append_entries(entries, verdicts, lambda ordinal: parsed["vouchers"][ordinal], account_map, options)
  invalid = [*invalid_skipped_vouchers(prepared["skippedDetails"]), *selected.invalid]

  result_account = result_closing_accounts(await resolve_company_entity_type(session, company_id))["closing"] or ""
  series_map = options.get("seriesMap") or {}
  vouchers = [
    {
      "sourceOrdinal": entry["sourceOrdinal"],
      "sourceId": entry["sourceId"],
      "date": entry["date"],
      "description": entry["description"],
      "amount": round_ore(sum(to_double(line["debit_amount"]) for line in entry["lines"])),
      "verdict": verdict["verdict"],
      "series": series_map.get(entry["series"], entry["series"]),
      "matchedVoucher": verdict["voucher"],
      "yearEnd": any(is_year_end_account(line["account_number"], result_account) for line in entry["lines"]),
    }
    for entry in entries
    if (verdict := verdicts[entry["sourceOrdinal"]])["verdict"] != "present"
  ]
  to_add = {entry["sourceOrdinal"] for entry in selected.entries}
  used = await _rows(session, "SELECT voucher_series FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :p", c=company_id, p=period["id"])
  year_series = {row["voucher_series"] for row in used}
  plan = SIEAppendPlan(
    fiscal_period_id=period["id"],
    base_import_id=base_import_id,
    refusal=None,
    fiscal_year=fiscal_year,
    counts={
      "total": len(parsed["vouchers"]),
      "present": selected.present,
      "conflicts": len(selected.conflicts),
      "possibleDuplicates": selected.possible_duplicates_skipped + selected.possible_duplicates_included,
      "new": sum(voucher["verdict"] == "new" for voucher in vouchers),
      "toAdd": len(selected.entries),
    },
    vouchers=vouchers[:_LIST_LIMIT],
    vouchers_truncated=len(vouchers) > _LIST_LIMIT,
    series=await _series(session, [entry["series"] for entry in entries if entry["sourceOrdinal"] in to_add], series_map, year_series),
    year_series=sorted(year_series, key=await sv_key(year_series, session)),
  )
  refusal = await _refusal(session, company_id, period, parsed, mappings, selected, invalid)
  if refusal is not None:
    return replace(plan, refusal=refusal)
  added = [voucher for voucher in vouchers if voucher["sourceOrdinal"] in to_add]
  return replace(plan, warnings=await _warnings(session, company_id, period, added))


async def _series(session: AsyncSession, booked: Sequence[str], series_map: Mapping[str, str], year_series: set[str]) -> list[dict[str, Any]]:
  key = await sv_key(set(booked), session)
  return [
    {"source": source, "target": series_map.get(source, source), "exists": source in year_series, "vouchers": booked.count(source)}
    for source in sorted(set(booked), key=key)
  ]


async def _refusal(
  session: AsyncSession,
  company_id: UUID | str,
  period: Mapping[str, Any],
  parsed: Mapping[str, Any],
  mappings: Sequence[Mapping[str, Any]],
  selected: SIEAppendGroupResult,
  invalid: Sequence[Mapping[str, Any]],
) -> SIEAppendRefusal | None:
  if selected.conflicts:
    return append_conflict_refusal(selected.conflicts)
  if get_effective_opening_balances(parsed)["balances"]:
    differences = await continuity.append_opening_balance_differences(session, uid(company_id), uid(period["id"]), period["period_start"], parsed, mappings)
    if differences:
      return _opening_balance_refusal(differences)
  if invalid:
    return append_invalid_refusal(invalid)
  if not selected.entries:
    return append_nothing_new_refusal(selected.present, selected.possible_duplicates_skipped)
  # The year itself was checked with the import's own sentence; this is the company's lock date.
  first = min(entry["date"] for entry in selected.entries)
  lock = await resolve_period_lock_for_date(session, company_id, first)
  if lock.status.lookup_failed:
    raise RuntimeError("SIE append plan: the company lock date could not be read")
  return _lock_date_refusal(lock.status.lock_date or first, first) if lock.layer == "company_lock_date" else None


async def _warnings(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any], added: Sequence[Mapping[str, Any]]) -> list[str]:
  warnings: list[str] = []
  dates = sorted(voucher["date"] for voucher in added)
  filed = await filed_vat_periods_of_dates(session, company_id, dates)
  for filing in distinct_filed_vat_periods(filed):
    inside = sum(day in filed and filed[day]["tax_period"] == filing["tax_period"] for day in dates)
    warnings.append(
      f"Momsdeklarationen för {filing['tax_period']} är redan inlämnad, och {inside} av de nya verifikationerna "
      + "hamnar i den perioden. Kontrollera om deklarationen behöver rättas."
    )
  year_end = [voucher["sourceId"] for voucher in added if voucher["yearEnd"]]
  if year_end:
    following = await _rows(
      session,
      "SELECT name, opening_balance_entry_id FROM fiscal_periods WHERE company_id = :c AND period_start > CAST(CAST(:e AS text) AS date) "
      + "ORDER BY period_start LIMIT 1",
      c=company_id,
      e=period["period_end"],
    )
    if following and following[0]["opening_balance_entry_id"]:
      name = following[0]["name"]
      warnings.append(
        f"{len(year_end)} av de nya verifikationerna är bokslutsverifikationer ({_named(year_end)}). "
        + f"Räkenskapsåret {name} har redan en bokförd ingående balans, som inte längre stämmer med årets utgående "
        + f"balans när de är tillagda. Rätta den ingående balansen för {name} efteråt (med följdändring till senare år)."
      )
  return warnings
