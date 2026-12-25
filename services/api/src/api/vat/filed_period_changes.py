"""What changed a filed momsdeklaration after it was filed (src/lib/vat/filed-period-changes.ts): verifikat posted into the
filed period afterwards, rättelser of its verifikat, and dates moved across its boundary.

Filing freezes nothing. The ledger's freezes are the fiscal-year close and lock and the company lock date, and a filing sets
neither, so a back-dated invoice, a correction on the original's date (a storno keeps it) or a voucher from an integration
lands in a period Skatteverket already has. This says which filed period moved, by how much per ruta, and through which
verifikat. What the company does about it (a corrected declaration, or moving the verifikat to an open period) is its call;
the change does not reach Skatteverket by itself.

"After the filing" starts at the end of the Stockholm day of the latest filing (a record carries the date only), and never
before the period's own last day (an old mark dated inside the period). The record keeps the first filing date (a kvittens
confirms a mark, it never moves it), so a corrected declaration signed later through the Skatteverket connection is read from
the connection's own submission state: without it, every change the newer declaration already carries would stay flagged.
History imported after that (the period was declared in an earlier system) is the books as filed: the first import batch is
the baseline and only what follows it counts.

Which verifikat the rutor read is the SQL's decision, asked of the same helper get_vat_declaration_totals reads
(vat_declaration_special_entries): a tagged momsredovisning, the posted bokslut, a kontantmetod cut-off reversal, a carried
opening balance and a momsredovisning-shaped verifikat are left out. Each counted verifikat moves the rutor by the fold the
declaration files (rutor_change_of_lines), with the company's own account classification and the interim lines (17xx, 29xx) of
a verifikat that books a deferred or accrued invoice sale read as that sale (read_deferred_sale_lines, crm#1919): the invoice
moves its whole sale, a month of its periodisering nets to nothing.

Only verifikat move a filed period here. A change to how the declaration reads verifikat it already holds moves its figure
without being listed.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import end_of_day_iso_stockholm, today_iso_stockholm
from api.common.logger import create_logger
from api.common.pdf.number_text import js_date_parse_ms
from api.money import from_double, to_double
from api.reports import vat_revenue_accounts
from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.reports.vat_declaration import DeclarationLine, InvoiceDeferralShares, fetch_invoice_deferral_shares, read_deferred_sale_lines
from api.vat import filing_record_store
from api.vat.declaration_totals_rpc import vat_declaration_special_entries
from api.vat.filed_period_changes_repository import FiledPeriodChangesRepository
from api.vat.filing_record import VatFilingRecord
from api.vat.voucher_vat_impact import VoucherImpactLine, momsredovisning_shape_of_lines, rutor_change_of_lines

log = create_logger("vat/filed-period-changes")

type RutorChange = dict[str, Decimal]
type ChangeKind = Literal["posted", "rattelse", "redated"]
# Rows as PostgREST carried them: ids, dates and instants are text.
type Row = Mapping[str, Any]


class VatFilingChangeVoucher(TypedDict):
  journal_entry_id: str
  voucher: str
  entry_date: str
  changed_at: str
  kind: ChangeKind
  rutor_change: RutorChange


class VatFilingChange(TypedDict):
  """api.vat.schemas.VatFilingChange is its wire shape."""

  changed_after: str
  rutor_change: RutorChange
  verifikat: list[VatFilingChangeVoucher]


class VatFilingRecordWithChange(VatFilingRecord):
  changed_after_filing: VatFilingChange | None


# Why vat_declaration_special_entries leaves a verifikat out of the rutor.
_LEFT_OUT_REASONS = frozenset({"kontantmetod_cutoff", "carried_opening_balance", "momsredovisning_shape"})


def _instant(iso: str) -> int:
  """Date.parse of an instant a filing or a row carries."""
  ms = js_date_parse_ms(iso)
  if ms is None:
    raise ValueError(f"not an instant: {iso}")
  return ms


def _moment(iso: str) -> datetime:
  return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=_instant(iso))


def _posted_at(entry: Row) -> str:
  at: str = entry["committed_at"] or entry["created_at"]
  return at


def _add_into(target: RutorChange, change: RutorChange, sign: Literal[1, -1] = 1) -> None:
  for box, amount in change.items():
    target[box] = target.get(box, Decimal(0)) + sign * amount


def _moved(change: RutorChange) -> RutorChange:
  return {box: amount for box, amount in change.items() if amount != 0}


def _amount(value: Any) -> Decimal:
  return from_double(to_double(value)) if value else Decimal(0)


def _lines_change(entry_id: str, lines: Sequence[VoucherImpactLine] | None, accounts: Mapping[str, Any], deferrals: InvoiceDeferralShares) -> RutorChange:
  """How one verifikat's lines move the rutor, read as the declaration reads them: an interim line (17xx or 29xx) of a
  deferred or accrued invoice sale counts as that sale."""
  read: list[DeclarationLine] = [
    {"account_number": line["account_number"], "debit_amount": _amount(line["debit_amount"]), "credit_amount": _amount(line["credit_amount"])}
    for line in lines or ()
  ]
  return rutor_change_of_lines(read_deferred_sale_lines(entry_id, read, deferrals), accounts)


def _in_period(day: str | None, filing: VatFilingRecord) -> bool:
  return day is not None and filing["period_start"] <= day <= filing["period_end"]


def filing_baseline(filed_on: str, period_end: str, connection_signed_at: str | None = None) -> str:
  """filingBaseline: the instant changes start counting for a filing, before history imports. A signing through the
  connection on or after the record's date is the latest filing and has an exact instant (the kvittens cron's), so it is used
  as is. Otherwise the end of the record's filed day: a mark carries the date only. Never before the end of the period's last
  day (an old mark dated inside the period)."""
  if connection_signed_at and today_iso_stockholm(_moment(connection_signed_at)) >= filed_on:
    period_over = end_of_day_iso_stockholm(period_end)
    return connection_signed_at if _instant(connection_signed_at) > _instant(period_over) else period_over
  return end_of_day_iso_stockholm(max(filed_on, period_end))


def _submission_key(filing: VatFilingRecord) -> str:
  """The Skatteverket integration's key for a period's submission state: the period's last month, YYYYMM."""
  return f"submission_{filing['period_end'][:4]}{filing['period_end'][5:7]}"


def _parse_submission_state(value: Any) -> Mapping[str, Any] | None:
  """The stored submission state: a JSON object, or the same object stored as a JSON string."""
  if isinstance(value, str):
    try:
      value = json.loads(value)
    except ValueError:
      # Not JSON: a state this module cannot read carries no signing date.
      return None
  return value if isinstance(value, Mapping) else None


async def _connection_signings(repository: FiledPeriodChangesRepository) -> dict[str, str]:
  """When each period was last signed through the Skatteverket connection, by submission key: the kvittens cron's updatedAt
  on a `signed` submission state. Empty when the integration is off or nothing was filed through it."""
  signed_at: dict[str, str] = {}
  for row in await repository.list_submission_states():
    state = _parse_submission_state(row["value"])
    if state is None or state.get("status") != "signed":
      continue
    updated_at = state.get("updatedAt")
    if isinstance(updated_at, str) and js_date_parse_ms(updated_at) is not None:
      signed_at[row["key"]] = updated_at
  return signed_at


def baseline_after_imports(entries: Sequence[Row], after: str) -> str:
  """baselineAfterImports: the baseline after history imported once the period was filed: the end of the first import batch
  posted after `after`, or `after` itself."""
  imports = [entry for entry in entries if entry["source_type"] == "import" and _instant(_posted_at(entry)) > _instant(after)]
  if not imports:
    return after
  first = min(imports, key=lambda entry: _instant(_posted_at(entry)))
  key = "id" if first["import_batch_id"] is None else "import_batch_id"
  return max((_posted_at(entry) for entry in imports if entry[key] == first[key]), key=_instant)


class _Changes:
  """The company's ledger as the changes are read from it; what only a changed period needs is read once, on demand."""

  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = UUID(str(company_id))
    self.repository = FiledPeriodChangesRepository(session, company_id)
    self.closing_ids: set[str] = set()
    self.rattelser: list[Row] = []
    self.rattelse_entries: dict[str, Row] = {}
    self._accounts: Mapping[str, Any] | None = None
    self._deferrals: InvoiceDeferralShares | None = None
    self._tax_accounts: list[str] | None = None

  async def load(self, earliest: str) -> None:
    self.rattelser = [pg_row(row) for row in await self.repository.list_rattelser_after(_moment(earliest))]
    self.closing_ids = {str(entry_id) for entry_id in await self.repository.list_closing_entry_ids()}
    entry_ids = {UUID(row["journal_entry_id"]) for row in self.rattelser}
    entries = await self.repository.list_entries(sorted(entry_ids)) if entry_ids else []
    self.rattelse_entries = {entry["id"]: entry for entry in map(pg_row, entries)}

  async def accounts(self) -> Mapping[str, Any]:
    if self._accounts is None:
      self._accounts = await vat_revenue_accounts.fetch_dynamic_vat_accounts(self.session, self.company_id)
    return self._accounts

  async def deferrals(self) -> InvoiceDeferralShares:
    if self._deferrals is None:
      self._deferrals = await fetch_invoice_deferral_shares(self.session, self.company_id)
    return self._deferrals

  async def tax_accounts(self) -> list[str]:
    from api.tax.service import skattekonto_shape_accounts

    if self._tax_accounts is None:
      self._tax_accounts = await skattekonto_shape_accounts(self.session, self.company_id)
    return self._tax_accounts

  def _rattelser_of(self, filing: VatFilingRecord, baseline: str) -> list[Row]:
    """The rättelser after the baseline that move the filing."""

    def moves(row: Row) -> bool:
      if _instant(row["created_at"]) <= _instant(baseline):
        return False
      entry = self.rattelse_entries.get(row["journal_entry_id"])
      # A verifikat posted after the baseline is counted whole by its current lines and date; only one the filing already
      # read moves by a rättelse.
      if entry is None or _instant(_posted_at(entry)) > _instant(baseline):
        return False
      if row["rattelse_type"] == "lines":
        return _in_period(entry["entry_date"], filing)
      return _in_period(row["old_entry_date"], filing) != _in_period(row["new_entry_date"], filing)

    return [row for row in self.rattelser if moves(row)]

  async def after(self, filing: VatFilingRecord, filed_at: str, entries: Sequence[Row]) -> VatFilingChange | None:
    """What moved the filing since `filed_at`; `entries` are the verifikat posted into its period since then."""
    baseline = baseline_after_imports(entries, filed_at)
    late = [entry for entry in entries if _instant(_posted_at(entry)) > _instant(baseline)]
    rattelser = self._rattelser_of(filing, baseline)
    if not late and not rattelser:
      return None

    accounts = await self.accounts()
    deferrals = await self.deferrals()
    special = await vat_declaration_special_entries(
      self.session,
      self.company_id,
      date.fromisoformat(filing["period_start"]),
      date.fromisoformat(filing["period_end"]),
      VAT_ACCOUNTS,
      VAT_SETTLEMENT_NET_ACCOUNTS,
    )
    left_out = {row["journal_entry_id"] for row in special if row["reason"] in _LEFT_OUT_REASONS}

    def read_by_rutor(entry: Row) -> bool:
      return entry["source_type"] != "vat_settlement" and not (entry["status"] == "posted" and entry["id"] in self.closing_ids) and entry["id"] not in left_out

    late = [entry for entry in late if read_by_rutor(entry)]
    line_ids = {entry["id"] for entry in late} | {row["journal_entry_id"] for row in rattelser if row["rattelse_type"] == "metadata"}
    lines: dict[str, list[Row]] = {}
    if line_ids:
      for line in await self.repository.list_lines(sorted(map(UUID, line_ids))):
        lines.setdefault(str(line["journal_entry_id"]), []).append(line)

    total: RutorChange = {}
    verifikat: list[VatFilingChangeVoucher] = []

    def record(entry: Row, changed_at: str, kind: ChangeKind, change: RutorChange) -> None:
      non_zero = _moved(change)
      if not non_zero:
        return
      _add_into(total, non_zero)
      verifikat.append(
        {
          "journal_entry_id": entry["id"],
          "voucher": format_voucher(entry),
          "entry_date": entry["entry_date"],
          "changed_at": changed_at,
          "kind": kind,
          "rutor_change": non_zero,
        }
      )

    for entry in late:
      record(entry, _posted_at(entry), "posted", _lines_change(entry["id"], lines.get(entry["id"]), accounts, deferrals))
    for row in rattelser:
      entry = self.rattelse_entries[row["journal_entry_id"]]
      change: RutorChange = {}
      if row["rattelse_type"] == "lines":
        if not read_by_rutor(entry):
          continue
        _add_into(change, _lines_change(entry["id"], row["added_lines"], accounts, deferrals))
        _add_into(change, _lines_change(entry["id"], row["struck_lines"], accounts, deferrals), -1)
        record(entry, row["created_at"], "rattelse", change)
        continue
      entry_lines = lines.get(entry["id"], [])
      moved_in = _in_period(row["new_entry_date"], filing)
      if moved_in and not read_by_rutor(entry):
        continue
      if not moved_in:
        # Moved out: the period's special entries no longer list it, so the shape is judged on its own lines, as a staged
        # voucher is.
        shaped = momsredovisning_shape_of_lines(entry_lines, await self.tax_accounts())
        if entry["source_type"] == "vat_settlement" or entry["id"] in self.closing_ids or shaped:
          continue
      _add_into(change, _lines_change(entry["id"], entry_lines, accounts, deferrals), 1 if moved_in else -1)
      record(entry, row["created_at"], "redated", change)

    moved = _moved(total)
    if not moved:
      return None
    return {"changed_after": baseline, "rutor_change": moved, "verifikat": sorted(verifikat, key=lambda v: _instant(v["changed_at"]))}


async def with_changes_after_filing(session: AsyncSession, company_id: UUID | str, filings: Sequence[VatFilingRecord]) -> list[VatFilingRecordWithChange]:
  """withChangesAfterFiling: every filing record with the change made to its period since it was filed
  (`changed_after_filing`), or None when the period's declaration still reads as filed. Read-only."""
  if not filings:
    return []
  changes = _Changes(session, company_id)
  signings = await _connection_signings(changes.repository)
  baselines = [filing_baseline(filing["filed_on"], filing["period_end"], signings.get(_submission_key(filing))) for filing in filings]
  # Most periods have no late verifikat, so the reads per filing run only for the few that changed.
  late: list[list[Row]] = [[] for _ in filings]
  periods = [
    (date.fromisoformat(filing["period_start"]), date.fromisoformat(filing["period_end"]), _moment(baseline))
    for filing, baseline in zip(filings, baselines, strict=True)
  ]
  for entry in await changes.repository.list_posted_after(periods):
    late[entry["filing"] - 1].append(pg_row(entry))
  await changes.load(min(baselines, key=_instant))
  return [
    {**filing, "changed_after_filing": await changes.after(filing, baseline, entries)}
    for filing, baseline, entries in zip(filings, baselines, late, strict=True)
  ]


async def list_vat_filings_with_changes(session: AsyncSession, company_id: UUID | str) -> list[VatFilingRecordWithChange]:
  """listVatFilingsWithChanges: the company's filing records with what changed each period since it was filed, for every door
  that lists filings (the VAT page, v1, MCP). The list is what the VAT page opens its period from, so a failed change read
  does not take it down: every record then answers None and the failure is logged."""
  filings = await filing_record_store.list_vat_filings(session, company_id)
  try:
    async with session.begin_nested():
      return await with_changes_after_filing(session, company_id, filings)
  except Exception as err:  # whatever the read failed with
    log.error("changes after filing could not be read", err, {"companyId": str(company_id)})  # noqa: TRY400 (the TS's log.error)
    return [{**filing, "changed_after_filing": None} for filing in filings]
