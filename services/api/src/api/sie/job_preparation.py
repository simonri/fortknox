"""An SIE import job's preparation: the file read once and stored in checkpoints, its accounts and dimensions made, and its
verifikat written as chunks for the ledger (port of src/lib/import/sie-job-preparation.ts).

Everything runs in bounded steps, each its own transaction, with the position in the job's manifest, so a run whose time is
up is resumed by the next where it stopped. A step made twice changes nothing. Nothing here writes the ledger. `job` is the
sie_imports row and is kept up to date; `deadline` is in epoch milliseconds."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.api_schemas.sie import SIEJobMappingsSchema, SIEJobOptionsSchema
from api.common.js_error import js_trim
from api.common.zod import safe_parse, zod_output
from api.companies.entity_type import resolve_company_entity_type, result_closing_accounts
from api.dimensions.carry import dimension_bag_key
from api.dimensions.errors import DimensionValidationError
from api.dimensions.resolver import validate_entry_dimensions
from api.dimensions.value_events import dimension_value_snapshot, emit_dimension_values_created
from api.money import ORE_ROUNDING_ACCOUNT, round_ore, to_double
from api.sie import append as sie_append
from api.sie import job_rpc as rpc
from api.sie import service
from api.sie.account_mapper import mappings_to_map
from api.sie.account_sync import build_sie_account_rows
from api.sie.artifact_scan import format_sie_artifact_warning, scan_sie_for_cp1252_artifacts
from api.sie.dimensions import collect_sie_dimension_usage
from api.sie.effective_balances import (
  get_effective_object_opening_balances,
  get_effective_opening_balances,
  has_opening_balance_voucher_candidate,
  select_object_opening_balances,
)
from api.sie.import_entries import (
  build_sie_migration_adjustment_entry,
  build_sie_opening_balance_entry,
  resolve_accumulating_dimensions,
  result_closing_movements_of,
  validate_ib_balance,
)
from api.sie.import_jobs import SIEJobValidationError, assert_sie_reporting_accounts
from api.sie.job_contract import (
  CHUNK_BYTES,
  SIE_JOB_VERSION,
  chunk_sie_entries,
  exceeds_sie_entry_limits,
  hash_sie_payload,
  json_bytes,
  now_ms,
  sie_final_ordinals,
)
from api.sie.job_validation import validate_sie_accounting_amounts, validate_sie_reporting_mappings
from api.sie.opening_balance_defaults import default_opening_balance_series
from api.sie.voucher_preparation import prepare_sie_vouchers, series_numbered_in_order

type Job = dict[str, Any]

# Where each kind of step keeps its receipts (chunk_no of phase 'prepare'), apart so that they stay stable when work
# resumes. The undo and the completion read the names', VAT defaults' and source ranges.
ACCOUNTS: Final = 0
DIMENSIONS: Final = 10_000
MAPPINGS: Final = 40_000
NAMES: Final = 50_000
NO_DOCUMENTS: Final = 60_000
VAT_DEFAULTS: Final = 70_000
SNAPSHOT: Final = 100_000
PREPARED: Final = 200_000
SNAPSHOT_METADATA: Final = 300_000
_DIMENSION_STEPS: Final = 1_000_000

STEP_ROWS: Final = 100

# The parsed file's lists, stored apart from the snapshot's root. The object balances (#OIB/#OUB, issue #3313) split the IB
# per project.
_SNAPSHOT_ARRAYS: Final = (
  "accounts",
  "openingBalances",
  "closingBalances",
  "resultBalances",
  "dimensions",
  "dimensionValues",
  "issues",
  "objectOpeningBalances",
  "objectClosingBalances",
)

_NO_SKIPS: Final = {"empty": 0, "unbalanced": 0, "unmapped": 0, "singleLine": 0, "total": 0}
_SKIP_COUNTERS: Final = {"unmapped": "unmapped", "unbalanced": "unbalanced", "single_line": "singleLine"}


def plain_job(row: Mapping[str, Any]) -> Job:
  """The sie_imports row with its ids and days as text, as the job's JSON holds them."""
  return {key: str(value) if isinstance(value, UUID) else value.isoformat() if type(value) is date else value for key, value in row.items()}


async def job_step[**P, T](session: AsyncSession, job: Job, call: Callable[..., Awaitable[T]], *args: Any) -> T:
  """sieJobRPC: one of the job's database steps under its lease, in a transaction of its own."""
  if json_bytes(list(args)) > CHUNK_BYTES:
    raise SIEJobValidationError(f"Importsteget {call.__name__} överskrider gränsen på 1 MB. Dela upp filens metadata och försök igen.")  # type: ignore[attr-defined]
  result = await call(session, job["company_id"], job["id"], job["worker_id"], job["job_attempt"], *args)
  await session.commit()
  return result


async def rows_of(session: AsyncSession, statement: str, job: Job, **params: Any) -> list[dict[str, Any]]:
  given = {"c": UUID(str(job["company_id"])), "i": UUID(str(job["id"])), **params}
  return [dict(row) for row in (await session.execute(text(statement), given)).mappings()]


_PREPARE_ROWS: Final = "FROM sie_import_chunks WHERE company_id = :c AND import_id = :i AND phase = 'prepare'"


async def read_checkpoint(session: AsyncSession, job: Job, number: int) -> Any:
  """readCheckpoint: what a prepare step stored, or None."""
  found = await rows_of(session, f"SELECT payload {_PREPARE_ROWS} AND chunk_no = :n", job, n=number)
  return found[0]["payload"][0] if found and found[0]["payload"] else None


async def _save_checkpoint(session: AsyncSession, job: Job, number: int, value: Any) -> None:
  await job_step(session, job, rpc.save_sie_import_chunk, "prepare", number, [value])


async def apply_metadata(session: AsyncSession, job: Job, kind: str, number: int, payload: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  return await job_step(session, job, rpc.apply_sie_import_metadata, number, kind, list(payload))


async def _progress(session: AsyncSession, job: Job, position: int | None = None, **manifest: Any) -> None:
  """checkpointProgress: how far the preparation has come."""
  after = {**job["manifest"], **manifest}
  reached = job["prepared_through"] if position is None else position
  await job_step(session, job, rpc.checkpoint_sie_preparation, after, reached)
  job["manifest"], job["prepared_through"] = after, reached


def job_input(job: Job) -> dict[str, Any]:
  """jobInput: the approved input as it was submitted. Neither a newer parser nor other mappings may reinterpret an
  accepted job. Duplicate mappings are kept: removing them would move the rows past checkpoints already made."""
  given = job["manifest"].get("input")
  if not given or given.get("version") != SIE_JOB_VERSION or given.get("sourceHash") != job["file_hash"]:
    raise SIEJobValidationError("Importens formatversion stöds inte av denna driftsättning. Återställ rätt version eller ångra importen.")
  mappings = safe_parse(SIEJobMappingsSchema, given.get("mappings"))
  options = safe_parse(SIEJobOptionsSchema, given.get("options"))
  if mappings.data is None or options.data is None:
    raise SIEJobValidationError("Importens kontomappningar eller inställningar är ogiltiga.")
  checked = {mapping["sourceAccount"]: mapping for mapping in zod_output(mappings.data)}
  return {
    **given,
    "mappings": [checked[mapping["sourceAccount"]] for mapping in given["mappings"]],
    "options": {**zod_output(options.data), "filename": given["options"].get("filename")},
  }


# ── The source ───────────────────────────────────────────────────────


def _day(value: Any) -> Any:
  if value is None or (isinstance(value, date) and not isinstance(value, datetime)):
    return value
  return value.date() if isinstance(value, datetime) else date.fromisoformat(value[:10])


def _revive(voucher: Mapping[str, Any]) -> dict[str, Any]:
  return {**voucher, "date": _day(voucher["date"]), "registrationDate": _day(voucher.get("registrationDate"))}


_GROUPS_PER_READ: Final = 20
"""Source voucher groups (at most 1 MB each) per read: the reads sit between the worker's last lease renewal and the
completion, which needs the lease still alive."""


async def read_sie_source_vouchers(session: AsyncSession, job: Job, groups: int) -> list[dict[str, Any]]:
  """readSIESourceVouchers: every voucher of the file. Read before the completion, which deletes the groups."""
  vouchers: list[dict[str, Any]] = []
  for first in range(0, groups, _GROUPS_PER_READ):
    count = min(_GROUPS_PER_READ, groups - first)
    start = SNAPSHOT + 1 + first
    found = await rows_of(
      session, f"SELECT payload {_PREPARE_ROWS} AND chunk_no >= :start AND chunk_no < :end ORDER BY chunk_no", job, start=start, end=start + count
    )
    if len(found) != count or not all(row["payload"] for row in found):
      raise RuntimeError("SIE source group missing")
    vouchers += [_revive(voucher) for row in found for voucher in row["payload"][0]]
  return vouchers


async def read_sie_snapshot(session: AsyncSession, job: Job) -> dict[str, Any]:
  """readSIESnapshot: the parsed file as it was stored, without its vouchers."""
  snapshot = await read_checkpoint(session, job, SNAPSHOT)
  if snapshot is None:
    raise RuntimeError("SIE source checkpoint missing")
  groups = await rows_of(
    session,
    f"SELECT payload {_PREPARE_ROWS} AND chunk_no >= :start AND chunk_no < :end ORDER BY chunk_no",
    job,
    start=SNAPSHOT_METADATA,
    end=SNAPSHOT_METADATA + snapshot["metadataGroups"],
  )
  if len(groups) != snapshot["metadataGroups"]:
    raise RuntimeError("SIE metadata checkpoint missing")
  for group in groups:
    for item in group["payload"][0]:
      snapshot["parsed"].setdefault(item["key"], []).append(item["value"])
  return snapshot


async def read_sie_closing_balances(session: AsyncSession, job: Job) -> list[dict[str, Any]]:
  """readSIEClosingBalances: the file's #UB rows. The snapshot's root holds none of its lists."""
  return (await read_sie_snapshot(session, job))["parsed"]["closingBalances"]


def _bounded_chunks[T: Mapping[str, Any]](entries: Sequence[T]) -> list[list[T]]:
  try:
    return list(chunk_sie_entries(entries))
  except ValueError as error:
    raise SIEJobValidationError(str(error)) from None


def _stored_voucher(voucher: Mapping[str, Any]) -> dict[str, Any]:
  return {**voucher, "sourceId": f"{voucher['series']}{voucher['number']}"}


async def _snapshot_source(session: AsyncSession, job: Job, deadline: float) -> dict[str, Any] | None:
  """snapshotSource: parse the file once and store the outcome in groups; the runs after that read it back, the question of
  which opening balances the file has included. None when the time is up."""
  if job["manifest"].get("snapshotComplete"):
    return await read_sie_snapshot(session, job)
  given = job_input(job)
  options = given["options"]
  content = await service.read_sie_job_source(session, job)
  parsed = service.parse_sie_file(content)
  service.apply_sie_fiscal_year(parsed, given.get("fiscalYear"))
  service.validate_sie_job_input(content, parsed, given["mappings"], options)
  stats = parsed["stats"]
  if stats["fiscalYearStart"] < job["fiscal_year_start"] or stats["fiscalYearEnd"] > job["fiscal_year_end"]:
    raise SIEJobValidationError("SIE-filens räkenskapsår stämmer inte med importens period.")
  groups = _bounded_chunks([_stored_voucher(voucher) for voucher in parsed["vouchers"]])
  metadata = _bounded_chunks(
    [
      {"sourceId": f"{key}:{index}", "key": key, "value": value, "lines": []}
      for key in _SNAPSHOT_ARRAYS
      for index, value in enumerate(parsed.get(key) or [], 1)
    ]
  )
  artifacts = scan_sie_for_cp1252_artifacts(parsed)
  effective = get_effective_opening_balances(parsed)
  snapshot = {
    "parsed": {**parsed, "vouchers": []},
    "voucherGroups": len(groups),
    "metadataGroups": len(metadata),
    "openingBalanceVoucherCandidate": has_opening_balance_voucher_candidate(parsed),
    **({"artifactWarning": format_sie_artifact_warning(artifacts)} if artifacts.flagged else {}),
    "sourceSeries": list(dict.fromkeys(voucher["series"] or options.get("voucherSeries") or "B" for voucher in parsed["vouchers"])),
    "hasCurrentYearIb": bool(effective["balances"]),
    "numberedInOrder": series_numbered_in_order(parsed["vouchers"]),
  }
  await _save_checkpoint(session, job, SNAPSHOT, {**snapshot, "parsed": {**snapshot["parsed"], **{key: [] for key in _SNAPSHOT_ARRAYS}}})
  for name, base, payloads in (("snapshotMetadataThrough", SNAPSHOT_METADATA, metadata), ("snapshotThrough", SNAPSHOT + 1, groups)):
    for n in range(job["manifest"].get(name) or 0, len(payloads)):
      if now_ms() > deadline:
        return None
      await _save_checkpoint(session, job, base + n, payloads[n])
      await _progress(session, job, **{name: n + 1})
  await _progress(
    session,
    job,
    snapshotComplete=True,
    effectiveOpeningBalances=effective["balances"],
    derivedFromPriorYearUB=effective["derivedFromPriorYearUB"],
    effectiveObjectOpeningSource=get_effective_object_opening_balances(parsed).source,
  )
  return snapshot


# ── Accounts and dimensions ──────────────────────────────────────────


def _generated_account(number: str) -> dict[str, Any]:
  same = {"sourceAccount": number, "targetAccount": number, "sourceName": "", "targetName": ""}
  return {**same, "confidence": 1, "matchType": "exact", "isOverride": False}


async def _create_metadata(session: AsyncSession, job: Job, snapshot: dict[str, Any], deadline: float, difference_account: str) -> bool:
  """createMetadata: the chart's missing accounts, then the file's dimensions and values: the declared ones first, then the
  ones only a voucher line names, group by group. The accounts of the job's own lines are included: 3740 takes the
  migration adjustment's öre and `difference_account` the opening balance's difference."""
  generated = [_generated_account(number) for number in (ORE_ROUNDING_ACCOUNT, difference_account)]
  accounts = build_sie_account_rows(job["company_id"], job["user_id"], [*generated, *job_input(job)["mappings"]])
  for n in range(job["manifest"].get("accountsThrough") or 0, len(accounts), STEP_ROWS):
    if now_ms() > deadline:
      return False
    await apply_metadata(session, job, "accounts", ACCOUNTS + n // STEP_ROWS, accounts[n : n + STEP_ROWS])
    await _progress(session, job, accountsThrough=n + STEP_ROWS)
  for group in range(job["manifest"].get("dimensionsGroup", -1), snapshot["voucherGroups"]):
    if now_ms() > deadline:
      return False
    if not await _register_dimensions(session, job, snapshot["parsed"], group, deadline):
      return False
  if not await announce_created_dimension_values(session, job, deadline):
    return False
  await _progress(session, job, metadataComplete=True)
  return True


async def _register_dimensions(session: AsyncSession, job: Job, parsed: dict[str, Any], group: int, deadline: float) -> bool:
  if group < 0:
    usage = collect_sie_dimension_usage(parsed)
  else:
    vouchers = await read_checkpoint(session, job, SNAPSHOT + 1 + group)
    if vouchers is None:
      raise RuntimeError("SIE voucher snapshot missing")
    usage = collect_sie_dimension_usage({**parsed, "dimensions": [], "dimensionValues": [], "vouchers": vouchers})
  if usage.invalid_codes:
    raise SIEJobValidationError(f"Ogiltiga dimensionskoder: {', '.join(list(usage.invalid_codes)[:5])}")
  plans: tuple[tuple[str, list[dict[str, Any]]], ...] = (
    ("dimensions", [{"sie_dim_no": number, "name": dim.name, "parent_sie_dim_no": dim.parent} for number, dim in usage.dims.items()]),
    ("dimension_values", [{"sie_dim_no": value.sie_dim_no, "code": value.code, "name": value.name} for value in usage.values.values()]),
  )
  for kind in range(job["manifest"].get("dimensionKind") or 0, len(plans)):
    name, payload = plans[kind]
    for n in range(job["manifest"].get("dimensionRows") or 0, len(payload), STEP_ROWS):
      if now_ms() > deadline:
        return False
      number = _DIMENSION_STEPS + (group + 1) * 20_000 + kind * 10_000 + n // STEP_ROWS
      await apply_metadata(session, job, name, number, payload[n : n + STEP_ROWS])
      await _progress(session, job, dimensionRows=n + STEP_ROWS)
    await _progress(session, job, dimensionKind=kind + 1, dimensionRows=0)
  tagged = (job["manifest"].get("taggedLines") or 0) + usage.tagged_lines
  await _progress(session, job, dimensionsGroup=group + 1, dimensionKind=0, dimensionRows=0, taggedLines=tagged)
  return True


ANNOUNCE_PAGE: Final = 200


async def announce_created_dimension_values(session: AsyncSession, job: Job, deadline: float) -> bool:
  """announceCreatedDimensionValues (accounted#193): dimension_value.created for each value this import inserted; the ones
  the company already had are not its own. A page at a time, the position in the manifest, so a migration with thousands of
  projects resumes where it stopped. False when the time is up. The page's events and its checkpoint commit together."""
  position = job["manifest"].get("dimensionValuesAnnounced") or 0
  while True:
    if now_ms() > deadline:
      return False
    created = await rows_of(
      session,
      """SELECT v.id, v.dimension_id, v.code, v.name, v.is_active, v.start_date, v.end_date, d.id AS known, d.sie_dim_no, d.name AS dimension_name
           FROM dimension_values v LEFT JOIN dimensions d ON d.id = v.dimension_id AND d.company_id = v.company_id
          WHERE v.company_id = :c AND v.created_by_import_id = :i ORDER BY v.id OFFSET :offset LIMIT :limit""",
      job,
      offset=position,
      limit=ANNOUNCE_PAGE,
    )
    if not created:
      return True
    values = [
      dimension_value_snapshot(row, {"id": row["known"], "sie_dim_no": row["sie_dim_no"], "name": row["dimension_name"]}) for row in created if row["known"]
    ]
    await emit_dimension_values_created(session, company_id=job["company_id"], user_id=job["execution_actor_id"] or job["user_id"], values=values)
    position += len(created)
    await _progress(session, job, dimensionValuesAnnounced=position)
    if len(created) < ANNOUNCE_PAGE:
      return True


# ── The entries ──────────────────────────────────────────────────────


async def job_account_ids(session: AsyncSession, job: Job) -> dict[str, str]:
  found = await session.execute(text("SELECT id, account_number FROM chart_of_accounts WHERE company_id = :c"), {"c": UUID(str(job["company_id"]))})
  return {row.account_number: str(row.id) for row in found}


def to_prepared(entry: Mapping[str, Any], job: Mapping[str, Any], ordinal: int, account_ids: Mapping[str, str]) -> dict[str, Any]:
  """toPrepared: one of the job's own two verifikat, the IB or the migration adjustment. One net line per account and
  project, so that many source accounts mapped to one stay within a chunk."""
  net: dict[tuple[str, str], tuple[str, dict[str, str], Any]] = {}
  for line in entry["lines"]:
    account, dimensions = line["account_number"], line.get("dimensions") or {}
    key = (account, dimension_bag_key(dimensions))
    before = net[key][2] if key in net else 0
    amount = round_ore(to_double(before) + to_double(line["debit_amount"]) - to_double(line["credit_amount"]))
    net[key] = (account, net[key][1] if key in net else dimensions, amount)
  opening = entry["source_type"] == "opening_balance"
  return {
    "sourceId": "IB" if opening else "MIGRATION_ADJUSTMENT",
    "sourceOrdinal": ordinal,
    "sieImportId": str(job["id"]),
    "series": "M" if entry.get("voucher_series") is None else entry["voucher_series"],
    "date": entry["entry_date"],
    "description": entry["description"],
    "sourceSeries": None,
    "sourceNumber": None,
    "sourceType": "opening_balance" if opening else "import",
    "lines": [
      {
        "account_number": account,
        "account_id": account_ids.get(account),
        "debit_amount": max(amount, 0),
        "credit_amount": max(-amount, 0),
        "currency": "SEK",
        "line_description": entry["description"],
        "sort_order": index,
        "dimensions": dimensions,
      }
      for index, (account, dimensions, amount) in enumerate(moved for moved in net.values() if moved[2] != 0)
    ],
  }


async def prepare_sie_opening_balance(
  session: AsyncSession,
  company_id: UUID,
  build: Callable[[bool], dict[str, Any] | None],
  split: bool,
  prepare: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
  """prepareSIEOpeningBalance: the IB, split per project when the file has object balances (issue #3313), and why the split
  was refused. It is then booked per account, as an import that ignored #OIB did: when the dimension registry refuses an
  object (the chunk writer does not ask it), or when the split is larger than one entry may be, which would fail the job."""
  entry = build(split)
  if entry is None:
    return None
  prepared = prepare(entry)
  if not split:
    return prepared, None
  refusal: dict[str, Any]
  if exceeds_sie_entry_limits(prepared):
    refusal = {"reason": "line_limit", "lines": len(prepared["lines"])}
  else:
    try:
      await validate_entry_dimensions(session, company_id, entry["lines"])
      return prepared, None
    except DimensionValidationError as error:
      refusal = {"reason": "registry", "detail": error.message}
  untagged = build(False)
  return None if untagged is None else (prepare(untagged), refusal)


def _add(net: dict[str, Any], account: str, amount: Any) -> None:
  net[account] = round_ore(to_double(net.get(account, 0)) + to_double(amount))


def _skipped_sample(sample: list[dict[str, Any]], skipped: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The skipped vouchers the adjustment's text names: the first and last, and the earliest and latest by date. The whole
  list is in the groups' checkpoints."""
  found = [*sample, *(detail for detail in skipped if detail["reason"] in _SKIP_COUNTERS)]
  if len(found) <= 8:
    return found
  return [found[0], min(found, key=lambda detail: detail["date"]), max(found, key=lambda detail: detail["date"]), found[-1]]


async def prepare_sie_job(session: AsyncSession, job: Job, deadline: float) -> bool:
  """prepareSIEJob: prepare the claimed job until it is sealed (True) or the time is up (False), and then the next run goes
  on. A refusal raises SIEJobValidationError: nothing has been booked."""
  job.update(plain_job(job))
  given = job_input(job)
  options = given["options"]
  snapshot = await _snapshot_source(session, job, deadline)
  if snapshot is None:
    return False
  account_map = mappings_to_map(given["mappings"])
  selection = {"import_transactions": options["importTransactions"], "import_opening_balances": options["importOpeningBalances"]}
  validate_sie_reporting_mappings(snapshot["parsed"], account_map, **selection)
  # The IB difference goes to the legal form's result closing account (2099 AB, 2010 EF, 2069 ideell förening).
  difference_account = result_closing_accounts(await resolve_company_entity_type(session, UUID(job["company_id"])))["closing"]
  if not job["manifest"].get("metadataComplete") and not await _create_metadata(session, job, snapshot, deadline, difference_account):
    return False
  account_ids = await job_account_ids(session, job)
  for group in range(job["manifest"].get("preparedGroups") or 0, snapshot["voucherGroups"]):
    if now_ms() > deadline:
      return False
    await _prepare_group(session, job, snapshot, group, options, account_map, account_ids, selection, difference_account)
  await _prepare_final(session, job, snapshot, given, account_map, account_ids, difference_account)
  return True


async def _prepare_group(
  session: AsyncSession,
  job: Job,
  snapshot: dict[str, Any],
  group: int,
  options: Mapping[str, Any],
  account_map: Mapping[str, str],
  account_ids: Mapping[str, str],
  selection: Mapping[str, bool],
  difference_account: str,
) -> None:
  """One group of the file's vouchers as chunks for the writer, with the running totals the last step needs."""
  raw = await read_checkpoint(session, job, SNAPSHOT + 1 + group)
  if raw is None:
    raise RuntimeError("SIE source group missing")
  parsed = {**snapshot["parsed"], "vouchers": [_revive(voucher) for voucher in raw]}
  validate_sie_reporting_mappings(parsed, account_map, **selection)
  totals: dict[str, Any] = {"entries": 0, "movements": [], "skippedSample": [], "skippedCounts": _NO_SKIPS, **(job["manifest"].get("preparationTotals") or {})}
  first_ordinal, first_chunk = job["prepared_through"], job["manifest"].get("preparedChunks") or 0
  appending = options.get("onExistingPeriod") == "append"
  entries: list[dict[str, Any]] = []
  skipped: list[dict[str, Any]] = []
  if options["importTransactions"]:
    prepared = prepare_sie_vouchers(
      parsed,
      account_map,
      options.get("voucherSeries") or "B",
      job["id"],
      start_ordinal=first_ordinal,
      account_ids=account_ids,
      has_current_year_ib=snapshot["hasCurrentYearIb"],
      pending_number_gaps=totals.get("pendingNumberGaps"),
      # An append holds no numbers.
      numbered_in_order=() if appending else snapshot.get("numberedInOrder") or (),
      last_source_numbers=totals.get("lastSourceNumbers"),
    )
    entries, skipped = prepared["preparedEntries"], prepared["skippedDetails"]
    totals = {**totals, "pendingNumberGaps": prepared["pendingNumberGaps"], "lastSourceNumbers": prepared["lastSourceNumbers"]}
    if appending:
      entries, totals["append"] = await _new_entries(session, job, entries, skipped, parsed["vouchers"], first_ordinal, account_map, options, totals)
  totals["openingEntries"] = (totals.get("openingEntries") or 0) + sum(entry["sourceType"] == "opening_balance" for entry in entries)
  if totals["openingEntries"] > 1:
    raise SIEJobValidationError("Filen innehåller flera ingående balansverifikationer. Granska dem före import.")

  group_movements: dict[str, Any] = {}
  for entry in entries:
    for line in entry["lines"]:
      _add(group_movements, line["account_number"], to_double(line["debit_amount"]) - to_double(line["credit_amount"]))
  # The file's resultatavslut among these vouchers, for the adjustment's comparison with #RES.
  closing = result_closing_movements_of(entries, snapshot["parsed"]["stats"].get("fiscalYearEnd") or job["fiscal_year_end"], difference_account)
  if closing:
    recorded = dict(totals.get("resultClosingMovements") or [])
    for account, amount in closing.items():
      _add(recorded, account, amount)
    totals["resultClosingMovements"] = [[account, amount] for account, amount in recorded.items()]

  chunks = _bounded_chunks(entries)
  for number, payload in enumerate(chunks, first_chunk):
    await job_step(session, job, rpc.save_sie_import_chunk, "vouchers", number, payload)
  summary = {
    "entries": len(entries),
    "skipped": skipped,
    "movements": [[account, amount] for account, amount in group_movements.items()],
    "firstChunk": first_chunk,
    "chunkCount": len(chunks),
  }
  await _save_checkpoint(session, job, PREPARED + group, summary)

  movements = dict(totals["movements"])
  for account, amount in group_movements.items():
    _add(movements, account, amount)
  counts = dict(totals["skippedCounts"])
  for detail in skipped:
    counts["total"] += 1
    counts[_SKIP_COUNTERS.get(detail["reason"], "empty")] += 1
  totals = {
    **totals,
    "entries": totals["entries"] + len(entries),
    "movements": [[account, amount] for account, amount in movements.items()],
    "skippedCounts": counts,
    "skippedSample": _skipped_sample(totals["skippedSample"], skipped),
  }
  await _progress(session, job, first_ordinal + len(raw), preparedGroups=group + 1, preparedChunks=first_chunk + len(chunks), preparationTotals=totals)


async def _new_entries(
  session: AsyncSession,
  job: Job,
  entries: list[dict[str, Any]],
  skipped: list[dict[str, Any]],
  vouchers: list[dict[str, Any]],
  first_ordinal: int,
  account_map: Mapping[str, str],
  options: Mapping[str, Any],
  totals: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
  """What of the group an append books, against the books as they are now, and the running counts. A conflict, or a voucher
  that cannot be booked exactly as in the source, fails the preparation, so that nothing of the file is written."""
  program = job["manifest"].get("source_program")
  verdicts = await sie_append.read_sie_append_verdicts(
    session, job["company_id"], job["fiscal_period_id"], program if isinstance(program, str) else None, entries
  )
  selected = sie_append.select_sie_append_entries(entries, verdicts, lambda ordinal: vouchers[ordinal - first_ordinal], account_map, options)
  if selected.conflicts:
    raise SIEJobValidationError(sie_append.append_conflict_refusal(selected.conflicts).message)
  invalid = [*sie_append.invalid_skipped_vouchers(skipped), *selected.invalid]
  if invalid:
    raise SIEJobValidationError(sie_append.append_invalid_refusal(invalid).message)
  counts = totals.get("append") or _NOTHING_APPENDED
  return selected.entries, {
    "present": counts["present"] + selected.present,
    "possibleDuplicatesSkipped": counts["possibleDuplicatesSkipped"] + selected.possible_duplicates_skipped,
    "possibleDuplicatesIncluded": counts["possibleDuplicatesIncluded"] + selected.possible_duplicates_included,
  }


_NOTHING_APPENDED: Final = {"present": 0, "possibleDuplicatesSkipped": 0, "possibleDuplicatesIncluded": 0}


async def _prepare_final(
  session: AsyncSession,
  job: Job,
  snapshot: dict[str, Any],
  given: Mapping[str, Any],
  account_map: Mapping[str, str],
  account_ids: Mapping[str, str],
  difference_account: str,
) -> None:
  """The job's own verifikat, after the file's: the IB, and the migration adjustment for vouchers left out. Then the seal."""
  options, manifest = given["options"], job["manifest"]
  totals: Mapping[str, Any] = manifest.get("preparationTotals") or {"entries": 0, "movements": [], "skippedSample": [], "skippedCounts": _NO_SKIPS}
  counts = totals["skippedCounts"]
  left_out = counts["unbalanced"] + counts["unmapped"] + counts["singleLine"]
  if left_out:
    await _validate_adjustment_source(session, job, snapshot, given, account_map)
  movements = dict(totals["movements"])
  # The groups before a resumption are checked here.
  assert_sie_reporting_accounts(movements)

  # The IB as the whole file was read: possibly none, when a voucher stands in for it.
  parsed = {**snapshot["parsed"], "openingBalances": manifest["effectiveOpeningBalances"]}
  if not snapshot["hasCurrentYearIb"]:
    parsed["closingBalances"] = [balance for balance in parsed["closingBalances"] if balance["yearIndex"] != -1]
  ordinals = sie_final_ordinals(job["prepared_through"])
  final_entries: list[dict[str, Any]] = []
  sealed: dict[str, Any] = {"openingBalanceRounding": 0}
  if options["importOpeningBalances"] and not manifest.get("prior_activity") and snapshot["hasCurrentYearIb"]:
    rounding = validate_ib_balance(parsed, account_map).rounding_adjustment
    sealed = {"openingBalanceRounding": rounding, "openingBalanceDifferenceAccount": difference_account}
    series = js_trim(options.get("openingBalanceSeries") or "").upper() or default_opening_balance_series(snapshot["sourceSeries"])
    object_rows = select_object_opening_balances(snapshot["parsed"], manifest.get("effectiveObjectOpeningSource") or "none")
    accumulating = await resolve_accumulating_dimensions(session, UUID(job["company_id"])) if object_rows else None

    def build(split: bool) -> dict[str, Any] | None:
      rows = object_rows if split and accumulating is not None else []
      entry = build_sie_opening_balance_entry(job["fiscal_period_id"], parsed, account_map, rounding, series, difference_account, rows, accumulating)
      if entry is not None and manifest.get("derivedFromPriorYearUB"):
        entry["description"] += " (härledda från föregående års utgående balans)"
      return entry

    opening = await prepare_sie_opening_balance(
      session, UUID(job["company_id"]), build, bool(object_rows), lambda entry: to_prepared(entry, job, ordinals["openingBalance"], account_ids)
    )
    if opening is not None:
      final_entries.append(opening[0])
      if opening[1] is not None:
        sealed["openingBalanceSplitRefused"] = opening[1]
  delta_accounts, warnings = 0, []
  if left_out:
    adjustment = build_sie_migration_adjustment_entry(
      job["fiscal_period_id"], parsed, account_map, movements, totals["skippedSample"], left_out, dict(totals.get("resultClosingMovements") or [])
    )
    delta_accounts, warnings = adjustment.delta_accounts, adjustment.warnings
    if adjustment.input is not None:
      final_entries.append(to_prepared(adjustment.input, job, ordinals["adjustment"], account_ids))
  assert_sie_reporting_accounts([line["account_number"] for entry in final_entries for line in entry["lines"]])

  appending = options.get("onExistingPeriod") == "append"
  appended = totals.get("append") or _NOTHING_APPENDED
  if appending and totals["entries"] == 0:
    raise SIEJobValidationError(sie_append.append_nothing_new_refusal(appended["present"], appended["possibleDuplicatesSkipped"]).message)
  if options["importTransactions"] and snapshot["parsed"]["stats"]["totalVouchers"] > 0 and totals["entries"] == 0 and not final_entries:
    raise SIEJobValidationError("Importen skulle skapa 0 verifikationer. Granska kontomappningen och filen.")
  final_chunks = _bounded_chunks(final_entries)
  for number, payload in enumerate(final_chunks):
    await job_step(session, job, rpc.save_sie_import_chunk, "finalize", number, payload)
  after = {
    **manifest,
    "parserVersion": SIE_JOB_VERSION,
    "mappingVersion": SIE_JOB_VERSION,
    **sealed,
    "migrationAdjustmentAccounts": delta_accounts,
    "preparationWarnings": [*warnings, *([snapshot["artifactWarning"]] if snapshot.get("artifactWarning") else [])],
    "finalChunks": len(final_chunks),
    "skippedCounts": counts,
    "preparedEntries": totals["entries"],
    "approvedInputHash": hash_sie_payload(given),
    "finalOrdinals": ordinals,
    **({"appendCounts": appended} if appending else {}),
  }
  await job_step(session, job, rpc.seal_sie_import_preparation, after, manifest.get("preparedChunks") or 0)
  job["manifest"] = after


async def _validate_adjustment_source(
  session: AsyncSession, job: Job, snapshot: Mapping[str, Any], given: Mapping[str, Any], account_map: Mapping[str, str]
) -> None:
  source, candidate = snapshot["parsed"], snapshot.get("openingBalanceVoucherCandidate")
  if candidate is None:
    # A snapshot from before the flag was stored: the file is read again for this check alone.
    source = service.parse_sie_file(await service.read_sie_job_source(session, job))
    service.apply_sie_fiscal_year(source, given.get("fiscalYear"))
  validate_sie_accounting_amounts(
    source, account_map, import_transactions=False, import_opening_balances=False, migration_adjustment=True, opening_balance_voucher_candidate=candidate
  )
