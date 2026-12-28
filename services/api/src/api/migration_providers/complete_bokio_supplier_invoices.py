"""Complete Bokio's migrated supplier invoices from the Bokio source (port of
src/extensions/general/arcim-migration/lib/complete-bokio-supplier-invoices.ts).

One run takes the company's completion lease (api.parties.bokio_completion), joins our invoices to the source's on their
full identity, asks Bokio for the evidence of a batch and hands each invoice to the complete_bokio_supplier_invoice RPC,
which writes atomically and leaves a receipt. The lease, every receipt and every parked retry are committed as they land,
as each was a transaction of its own in Accounted: no lock is held while the provider is asked.

Summaries are dicts under their TS keys, the JSON /reconcile answers with. Times are epoch ms, as Date.now()."""

import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Hashable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID, uuid4

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, sqlstate
from api.common.execution_budget import ExecutionBudgetExceeded, query_in_execution_budget, with_execution_deadline
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.zod import js_trim
from api.documents import voucher_ref_resolver
from api.invoices.link_migrated_registration_vouchers import link_migrated_registration_vouchers
from api.migration_providers import provider_client, provider_data_fetcher, refresh_migrated_payment_state
from api.migration_providers.bokio_supplier_source import bokio_supplier_source
from api.migration_providers.entity_mapper import map_supplier_invoice
from api.migration_providers.migration_job_worker import MigrationDeadlineError, within_migration_deadline
from api.migration_providers.provider_dto import CREDIT_NOTE_TYPE_CODE
from api.money import js_math_round, to_double
from api.parties.bokio_completion import BokioCompletionError, claim_bokio_supplier_completion
from api.supplier_invoices.service import complete_bokio_supplier_invoice

log = structlog.get_logger("bokio-supplier-completion")

type Dto = dict[str, Any]
"""A SupplierInvoiceDto under its TS keys."""
type Row = dict[str, Any]
"""A supplier_invoices row: ids and the invoice date as text."""

_DAY_MS: Final = 86_400_000
_BATCH_SIZE: Final = 100
_DEFERRED_OUTCOMES: Final = frozenset({"provider_evidence_deferred", "write_rejected"})
"""Outcomes the RPC retries after 15 minutes: the provider or a write was in the way."""
BOKIO_RETIRE_AFTER_DAYS: Final = 7
"""A week of daily tries: what the unattended pass gives an invoice before it stops asking the provider."""


@dataclass(frozen=True, slots=True)
class BokioSupplierSnapshot:
  connection: provider_client.ResolvedConsent
  invoices: list[Dto]


def _now_ms() -> int:
  return round(time.time() * 1000)


def _epoch_ms(moment: datetime) -> int:
  return int(moment.timestamp() * 1000)


def _iso(ms: float) -> str:
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def bokio_account_key(connection: provider_client.ResolvedConsent, consent_id: str) -> str:
  org_number = re.sub(r"[^a-zA-Z0-9]", "", str(connection["consent"].get("org_number") or ""))
  return org_number or connection.get("providerCompanyId") or consent_id


async def load_bokio_supplier_snapshot(session: AsyncSession, company_id: str, consent_id: str) -> BokioSupplierSnapshot:
  connection = await provider_client.resolve_consent(session, company_id, consent_id)
  if connection["consent"]["provider"] != "bokio":
    raise RuntimeError("BOKIO_CONSENT_REQUIRED")
  # A refreshed token is stored before the provider is asked.
  await session.commit()
  invoices = await provider_data_fetcher.fetch_supplier_invoices_direct("bokio", connection["accessToken"], connection.get("providerCompanyId"))
  return BokioSupplierSnapshot(connection, invoices)


# ── Matching ──────────────────────────────────────────────────────────────────────────────────────────────────────


def _unique[T, K: Hashable](values: Iterable[T], key: Callable[[T], K | None]) -> dict[K, T]:
  """The values whose key occurs once. Ambiguity is measured across the full population, never only pending rows."""
  keyed = [(k, value) for value in values if (k := key(value))]
  counts = Counter(k for k, _ in keyed)
  return {k: value for k, value in keyed if counts[k] == 1}


def _identity(supplier: str, number: str | None, date: str, currency: str, total: Any, credit: bool | None) -> tuple[Any, ...] | None:
  if not is_iso_date_shaped(date) or not Decimal(str(total)).is_finite():
    return None
  return (supplier, number or None, date, currency, js_math_round(to_double(total) * 100), credit)


def match_bokio_supplier_invoices(
  rows: Sequence[Row], invoices: Sequence[Dto], suppliers: Sequence[Mapping[str, str]], mappings: Sequence[Mapping[str, str]]
) -> dict[str, Dto]:
  """matchBokioSupplierInvoices: our invoice id -> its source invoice. The join needs supplier, number, date, currency,
  amount and credit identity; a durable source mapping replaces the number, never the other facts."""
  sources = _unique(invoices, lambda dto: dto["id"])
  local_suppliers = _unique(suppliers, lambda supplier: js_trim(supplier["name"]))
  supplier_ids = {supplier["id"] for supplier in suppliers}

  def supplier_ref(dto: Dto) -> Mapping[str, str]:
    return (dto.get("_raw") or {}).get("supplierRef") or {}

  source_parties = {ref["id"]: ref["name"] for dto in invoices if (ref := supplier_ref(dto)).get("id") and ref.get("name")}
  unique_source_names = _unique(source_parties.items(), lambda party: js_trim(party[1]))
  party_mappings = {m["source_id"]: m["target_id"] for m in mappings if m["resource"] == "suppliers"}
  invoice_mappings = [m for m in mappings if m["resource"] == "supplierInvoices"]

  def source_supplier(dto: Dto) -> str | None:
    ref = supplier_ref(dto)
    if not ref.get("id"):
      return None
    mapped = party_mappings.get(ref["id"])
    if mapped in supplier_ids:
      return mapped
    name = js_trim(ref.get("name") or "")
    if unique_source_names.get(name, ("", ""))[0] != ref["id"] or name not in local_suppliers:
      return None
    return local_suppliers[name]["id"]

  def source_key(dto: Dto) -> tuple[Any, ...] | None:
    supplier = source_supplier(dto)
    if not supplier:
      return None
    total = abs(to_double(dto["legalMonetaryTotal"]["payableAmount"]["value"]))
    return _identity(supplier, dto.get("invoiceNumber"), dto["issueDate"], dto["currencyCode"], total, dto.get("invoiceTypeCode") == CREDIT_NOTE_TYPE_CODE)

  def local_key(row: Row, mapped_source: Dto | None = None) -> tuple[Any, ...] | None:
    # A supplier number the source reused on every invoice is stored without a number, the source number kept as
    # payment_reference (commit_provider_migration_records, crm#1039). Only the exact source map may vouch for such a row.
    number = row["supplier_invoice_number"]
    if number is None and mapped_source and mapped_source.get("invoiceNumber") and row.get("payment_reference") == mapped_source["invoiceNumber"]:
      number = mapped_source["invoiceNumber"]
    return _identity(row["supplier_id"], number, row["invoice_date"], row["currency"], row["total"], row["is_credit_note"])

  source_by_key = _unique(invoices, lambda dto: source_key(dto) if dto.get("invoiceNumber") else None)
  local_by_key = _unique(rows, lambda row: local_key(row) if row["supplier_invoice_number"] else None)
  mapped_targets = {m["target_id"] for m in invoice_mappings}
  mapped_by_target = _unique(invoice_mappings, lambda m: m["target_id"])

  result: dict[str, Dto] = {}
  for row in rows:
    mapping = mapped_by_target.get(row["id"])
    if row["id"] in mapped_targets and mapping is None:
      continue
    mapped_source = sources.get(mapping["source_id"]) if mapping else None
    key = local_key(row, mapped_source)
    if key is None:
      continue
    if mapping:
      candidate = mapped_source
    else:
      candidate = source_by_key.get(key) if key in local_by_key and local_by_key[key]["id"] == row["id"] else None
    if candidate is None or sources.get(candidate["id"]) is not candidate or source_key(candidate) != key:
      continue
    if any(m["source_id"] == candidate["id"] and m["target_id"] != row["id"] for m in invoice_mappings):
      continue
    result[row["id"]] = candidate
  return result


# ── One company ───────────────────────────────────────────────────────────────────────────────────────────────────


class BokioCompletionRpcError(RuntimeError):
  """`<rpc>: <sqlstate>`: a refused or failed RPC, without the database's message."""


async def _rpc[T](name: str, call: Awaitable[T]) -> T:
  try:
    return await query_in_execution_budget(call)
  except BokioCompletionError as error:
    raise BokioCompletionRpcError(f"{name}: {error.sqlstate}") from error
  except DBAPIError as error:
    raise BokioCompletionRpcError(f"{name}: {sqlstate(error) or 'DB_ERROR'}") from error


async def _read(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[Row]:
  result = await query_in_execution_budget(session.execute(text(sql), params))
  return [dict(row) for row in result.mappings()]


async def _read_register(session: AsyncSession, company_id: str) -> list[Row]:
  return await _read(
    session,
    """
    SELECT CAST(si.id AS text) AS id, CAST(si.user_id AS text) AS user_id, CAST(si.supplier_id AS text) AS supplier_id,
           si.supplier_invoice_number, si.payment_reference, CAST(si.invoice_date AS text) AS invoice_date, si.total, si.total_sek,
           si.subtotal, si.vat_amount, si.currency, si.is_credit_note, si.status, si.paid_at, si.updated_at, si.document_id,
           si.registration_journal_entry_id,
           EXISTS (SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = si.id) AS has_items
      FROM supplier_invoices si WHERE si.company_id = CAST(:c AS uuid) ORDER BY si.id
    """,
    {"c": company_id},
  )


def _is_unfinished(row: Row) -> bool:
  return (
    not row["has_items"]
    or row["document_id"] is None
    or (row["subtotal"] == row["total"] and row["vat_amount"] == 0)
    or row["registration_journal_entry_id"] is None
    or row["paid_at"] is None
    # The payment date the old import fabricated from the invoice date.
    or row["paid_at"] == datetime.fromisoformat(row["invoice_date"]).replace(tzinfo=UTC)
  )


async def complete_bokio_supplier_invoices(
  session: AsyncSession,
  *,
  company_id: str,
  consent_id: str,
  dry_run: bool = True,
  start: bool = False,
  deadline: float | None = None,
  snapshot: BokioSupplierSnapshot | None = None,
  retire_after_days: int | None = None,
) -> dict[str, Any]:
  """completeBokioSupplierInvoices. `start` enrolls the company; `retire_after_days` is the unattended pass's end
  condition: an invoice first tried that many days ago, whose last outcome was not a short deferral, is no longer a
  candidate. Unset (a person asking), all are retried."""
  end = deadline if deadline is not None else _now_ms() + 180_000
  run = _Run(session, company_id, consent_id, dry_run, end)
  try:
    return await with_execution_deadline(end, "bokio-supplier-completion", lambda: run.complete(start, snapshot, retire_after_days))
  except (ExecutionBudgetExceeded, MigrationDeadlineError):
    # The wait that was cut off may have left the transaction unusable; what landed is committed.
    await session.rollback()
    run.summary["partial"] = True
    return run.summary
  finally:
    if run.claimed:
      await run.release()


class _Run:
  def __init__(self, session: AsyncSession, company_id: str, consent_id: str, dry_run: bool, deadline: float) -> None:
    self.session = session
    self.company_id = company_id
    self.consent_id = consent_id
    self.dry_run = dry_run
    self.deadline = deadline
    self.run_id = uuid4()
    self.claimed = False
    self.summary: dict[str, Any] = {
      "dryRun": dry_run,
      "attempted": 0,
      "changed": 0,
      "rows": 0,
      "unresolved": 0,
      "failed": 0,
      "deferred": 0,
      "retired": 0,
      # Set when nothing was due: when the company has work again ('infinity' when it has none left).
      "nextAttemptAt": None,
      "pending": 0,
      "partial": False,
      "busy": False,
      "reports": [],
    }

  async def _commit(self) -> None:
    if not self.dry_run:
      await self.session.commit()

  async def _claim(self, *, start: bool = False, release: bool = False) -> dict[str, Any]:
    call = claim_bokio_supplier_completion(self.session, UUID(self.company_id), UUID(self.consent_id), self.run_id, start, release)
    return await _rpc("claim_bokio_supplier_completion", call)

  async def release(self) -> None:
    async def give_back() -> None:
      await self._claim(release=True)
      await self.session.commit()

    # A failed statement leaves its transaction unusable: the second try starts a fresh one. A lease not given back
    # expires on its own.
    for _ in range(2):
      try:
        await with_execution_deadline(_now_ms() + 3000, "bokio-release", give_back)
        return
      except Exception:
        with suppress(Exception):
          await self.session.rollback()

  async def complete(self, start: bool, snapshot: BokioSupplierSnapshot | None, retire_after_days: int | None) -> dict[str, Any]:
    session, company_id, dry_run, summary = self.session, self.company_id, self.dry_run, self.summary
    if not dry_run:
      if not (await self._claim(start=start))["claimed"]:
        summary["busy"] = True
        return summary
      self.claimed = True
      await self._commit()
    snapshot = snapshot or await load_bokio_supplier_snapshot(session, company_id, self.consent_id)
    account_key = bokio_account_key(snapshot.connection, self.consent_id)
    company = {"c": company_id}
    rows = await _read_register(session, company_id)
    suppliers = await _read(session, "SELECT CAST(id AS text) AS id, name FROM suppliers WHERE company_id = CAST(:c AS uuid) ORDER BY id", company)
    mappings = await _read(
      session,
      """SELECT resource, source_id, CAST(target_id AS text) AS target_id FROM migration_source_records
          WHERE company_id = CAST(:c AS uuid) AND provider = 'bokio' AND account_key = :k ORDER BY id""",
      {**company, "k": account_key},
    )
    progress = await _read(
      session,
      """SELECT CAST(invoice_id AS text) AS invoice_id, next_attempt_at, outcome, created_at FROM bokio_supplier_completion_entries
          WHERE company_id = CAST(:c AS uuid) ORDER BY id""",
      company,
    )
    matched = match_bokio_supplier_invoices(rows, snapshot.invoices, suppliers, mappings)
    # Only strongly matched identities may enter the payment-state refresh: a source number and date alone cannot.
    payment_refresh = await refresh_migrated_payment_state.refresh_migrated_supplier_payment_state(
      session, company_id=company_id, consent_id=self.consent_id, dry_run=dry_run, snapshot=snapshot, eligible_invoice_ids=matched.keys()
    )
    await self._commit()
    if not dry_run and matched:
      # The refresh moved updated_at: read the exact state the RPC compares under lock, keeping the identity match.
      latest = {
        row["id"]: row
        for row in await _read(
          session, "SELECT CAST(id AS text) AS id, updated_at, status, paid_at FROM supplier_invoices WHERE company_id = CAST(:c AS uuid)", company
        )
      }
      for row in rows:
        if row["id"] in matched:
          row.update(latest.get(row["id"], {}))
    summary["paymentRefresh"] = payment_refresh

    batch = self._due(rows, progress, retire_after_days)
    selected = [matched[row["id"]] for row in batch if row["id"] in matched]
    # Time is reserved for the writes and receipts.
    hydrated = await provider_data_fetcher.hydrate_supplier_invoices(
      "bokio",
      snapshot.connection["accessToken"],
      snapshot.connection.get("providerCompanyId"),
      selected,
      max(0, min(60_000, self.deadline - _now_ms() - 30_000)),
    )
    numbers = [int(to_double(dto["sourceVoucher"]["number"])) for dto in hydrated.invoices if dto.get("sourceVoucher")]
    vouchers = await within_migration_deadline(voucher_ref_resolver.fetch_vouchers_for_numbers(session, company_id, numbers), self.deadline)
    periods = await within_migration_deadline(voucher_ref_resolver.fetch_fiscal_periods(session, company_id), self.deadline)
    evidence = _Evidence(
      hydrated=hydrated,
      by_id={dto["id"]: dto for dto in hydrated.invoices},
      vouchers=voucher_ref_resolver.build_voucher_index(vouchers),
      periods=periods,
      entry_claims=Counter(ref["id"] for dto in snapshot.invoices if (ref := (dto.get("_raw") or {}).get("journalEntryRef") or {}).get("id")),
    )

    links: list[dict[str, Any]] = []
    for row in batch:
      if _now_ms() >= self.deadline - 10_000:
        summary["partial"] = True
        break
      original = matched.get(row["id"])
      dto = evidence.by_id.get(original["id"]) if original else None
      source, plan = evidence.plan(row, dto, company_id) if dto else (None, {"reason": "unmatched_or_ambiguous"})
      await self._complete_one(row, dto, source, plan, links)
    if _now_ms() < self.deadline - 5000 and links:
      await within_migration_deadline(
        link_migrated_registration_vouchers(session, company_id=company_id, invoices=links, bounded=True, dry_run=dry_run), self.deadline
      )
      await self._commit()
    summary["partial"] = summary["partial"] or summary["pending"] > 0
    return summary

  def _due(self, rows: Sequence[Row], progress: Sequence[Row], retire_after_days: int | None) -> list[Row]:
    """The next batch. A rejected invoice has a saved retry time, so open unsupported rows cannot monopolize a run."""
    now = _now_ms()
    due = {p["invoice_id"]: _epoch_ms(p["next_attempt_at"]) for p in progress}
    retired: set[str] = set()
    if retire_after_days is not None:
      retire_before = now - retire_after_days * _DAY_MS
      retired = {p["invoice_id"] for p in progress if p["outcome"] not in _DEFERRED_OUTCOMES and _epoch_ms(p["created_at"]) < retire_before}
    unfinished = [row for row in rows if _is_unfinished(row)]
    still_open = [row for row in unfinished if row["id"] not in retired]
    self.summary["retired"] = len(unfinished) - len(still_open)
    candidates = [row for row in still_open if self.dry_run or due.get(row["id"], 0) <= now]
    candidates.sort(key=lambda row: (due.get(row["id"], 0), row["status"] == "paid", row["id"]))
    self.summary["pending"] = len(candidates)
    # Nothing due: the cron parks the company until then instead of reading the provider again within minutes.
    if not self.dry_run and not candidates:
      self.summary["nextAttemptAt"] = _iso(min(due.get(row["id"], now) for row in still_open)) if still_open else "infinity"
    return candidates[:_BATCH_SIZE]

  async def _write(self, row: Row, source: dict[str, Any] | None, plan: dict[str, Any]) -> dict[str, Any]:
    receipt = await _rpc(
      "complete_bokio_supplier_invoice",
      complete_bokio_supplier_invoice(
        self.session,
        UUID(self.company_id),
        UUID(self.consent_id),
        UUID(row["id"]),
        self.run_id,
        source,
        {"updated_at": row["updated_at"], "total": row["total"], "supplier_id": row["supplier_id"]},
        plan,
        self.dry_run,
      ),
    )
    await self._commit()
    return receipt

  async def _complete_one(self, row: Row, dto: Dto | None, source: dict[str, Any] | None, plan: dict[str, Any], links: list[dict[str, Any]]) -> None:
    summary = self.summary
    invoice_id = row["id"]
    try:
      receipt = await self._write(row, source, plan)
    except Exception:
      # A lost reply may already have committed. The receipt is stored atomically, so the same run gets it back; otherwise
      # the refusal is checkpointed, so one bad row cannot starve later batches. A database outage leaves it pending.
      summary["failed"] += 1
      try:
        receipt = await self._write(row, None, {"reason": "write_rejected"})
      except Exception:
        summary["reports"].append({"invoiceId": invoice_id, "outcome": "write_unconfirmed", "changed": False})
        return
      summary["attempted"] += 1
      summary["pending"] -= 1
      if receipt["changed"]:
        summary["changed"] += 1
        summary["rows"] += receipt.get("rows") or 0
      summary["reports"].append({"invoiceId": invoice_id, "outcome": receipt["outcome"], "changed": receipt["changed"]})
      return

    registration = dto is not None and (dto.get("supplierEvidence") or {}).get("voucherKind") == "registration"
    if dto is not None and registration and plan.get("voucher_id") and receipt["outcome"] not in ("concurrent_change", "not_found"):
      links.append(
        {
          "invoiceId": invoice_id,
          "kind": "supplier",
          "sourceVoucher": dto.get("sourceVoucher"),
          "invoiceDate": row["invoice_date"],
          "totalSek": row["total_sek"],
          "currencyCode": row["currency"],
          "invoiceNumber": row["supplier_invoice_number"],
        }
      )
    summary["attempted"] += 1
    summary["pending"] -= 1
    summary["changed" if receipt["changed"] else "unresolved"] += 1
    summary["rows"] += receipt.get("rows") or 0
    report = {"invoiceId": invoice_id, "outcome": receipt["outcome"], "changed": receipt["changed"]}
    settlement_code = (receipt.get("settlement") or {}).get("code")
    summary["reports"].append(report | ({"settlementCode": settlement_code} if settlement_code else {}))


@dataclass(frozen=True, slots=True)
class _Evidence:
  """What the provider and the ledger say about the invoices of one batch."""

  hydrated: provider_data_fetcher.HydratedInvoices
  by_id: dict[str, Dto]
  vouchers: voucher_ref_resolver.VoucherIndex
  periods: list[voucher_ref_resolver.FiscalPeriodRow]
  entry_claims: Counter[str]
  """How many source invoices name each source verifikat, across the full register."""

  def plan(self, row: Row, dto: Dto, company_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The RPC's p_source and p_plan."""
    ref = dto.get("sourceVoucher") or {}
    evidence = dto.get("supplierEvidence") or {}
    unhydrated = dto["id"] in self.hydrated.unhydrated_ids
    entry_id = None
    if ref.get("series") and ref.get("date") and self.entry_claims[evidence.get("sourceEntryId") or ""] == 1:
      entry_id = voucher_ref_resolver.resolve_dated_ref(
        self.vouchers, self.periods, {"series": ref["series"], "number": int(to_double(ref["number"])), "date": ref["date"]}
      )
    vat_reason = evidence.get("vatReason")
    reason = "provider_evidence_deferred" if unhydrated else vat_reason if vat_reason is not None else "unresolved"
    # Only a source-matched row with the old import's exact signature may have its fabricated payment date removed.
    plan: dict[str, Any] = {"reason": reason, "clear_fabricated_date": not unhydrated}
    if entry_id:
      plan |= {"voucher_id": entry_id, "voucher_kind": evidence.get("voucherKind")}
    has_split = bool(evidence) and evidence["vatSource"] != "unresolved" and (evidence["vatSource"] != "voucher" or bool(entry_id))
    if has_split and dto["currencyCode"] == "SEK" and not row["is_credit_note"]:
      mapped = map_supplier_invoice(dto, row["user_id"], company_id, row["supplier_id"])
      plan["header"] = {"subtotal": mapped.invoice["subtotal"], "vat_amount": mapped.invoice["vat_amount"]}
      if not row["has_items"] and mapped.items:
        plan["items"] = mapped.items
    return bokio_supplier_source(dto, row["supplier_id"]), plan


# ── The unattended pass ───────────────────────────────────────────────────────────────────────────────────────────

_CLAIM_FAILED_RETRY_MS: Final = 60 * 60_000
"""How long a company whose claim failed waits: its place at the head of the queue goes to the next one."""
_CLAIM_REFUSED: Final = "claim_bokio_supplier_completion: P0001"
"""The connection the company was enrolled with is no longer accepted, or names another Bokio account. A person has to act
(the reconcile route re-arms the work), so no retry."""


class BokioCompletionQueueError(RuntimeError):
  """The queue could not be read; `code` tells a missing grant from an outage."""

  def __init__(self, code: str) -> None:
    super().__init__("BOKIO_COMPLETION_QUEUE_READ_FAILED")
    self.code = code


async def _set_next_attempt(session: AsyncSession, company_id: str, next_attempt_at: str, deadline: float, *, due_by: datetime | None = None) -> str | None:
  """Move an enrolled company no run holds, and with `due_by` only one still due then. Answers the failure's code."""
  still_due = "AND next_attempt_at <= :due_by" if due_by is not None else ""
  written = await within_migration_deadline(
    attempt(
      session,
      f"""UPDATE bokio_supplier_completion_work SET next_attempt_at = CAST(CAST(:next AS text) AS timestamptz)
           WHERE company_id = CAST(:c AS uuid) AND run_id IS NULL {still_due}""",
      {"next": next_attempt_at, "c": company_id, **({"due_by": due_by} if due_by is not None else {})},
    ),
    deadline,
  )
  if written.error is not None:
    return sqlstate(written.error) or "DB_ERROR"
  await session.commit()
  return None


async def run_bokio_supplier_completion(session: AsyncSession, deadline: float) -> list[dict[str, Any]]:
  """runBokioSupplierCompletion: the ten enrolled companies due longest. Deployment never enrolls a company."""
  started_at = datetime.fromtimestamp(_now_ms() / 1000, UTC)
  queue = await within_migration_deadline(
    attempt(
      session,
      """SELECT CAST(company_id AS text) AS company_id, CAST(consent_id AS text) AS consent_id FROM bokio_supplier_completion_work
          WHERE consent_id IS NOT NULL AND next_attempt_at <= :now ORDER BY next_attempt_at LIMIT 10""",
      {"now": started_at},
    ),
    deadline,
  )
  if queue.error is not None:
    raise BokioCompletionQueueError(sqlstate(queue.error) or "DB_ERROR")
  results: list[dict[str, Any]] = []
  for work in queue.rows:
    if _now_ms() >= deadline - 15_000:
      break
    company_id, consent_id = work["company_id"], work["consent_id"]
    try:
      result = await complete_bokio_supplier_invoices(
        session,
        company_id=company_id,
        consent_id=consent_id,
        dry_run=False,
        deadline=min(deadline, _now_ms() + 120_000),
        retire_after_days=BOKIO_RETIRE_AFTER_DAYS,
      )
      results.append(result)
      # The release just made the company due again in a minute. With nothing due, park it until its next retry, or for
      # good when no invoice is left to ask about; the reconcile route's release re-arms it.
      if result["nextAttemptAt"] and not result["partial"] and not result["busy"]:
        await _park(session, company_id, result["nextAttemptAt"], deadline)
    except Exception as failure:
      reason = str(failure)
      refused = reason == _CLAIM_REFUSED
      await _push_back(session, company_id, "infinity" if refused else _iso(_now_ms() + _CLAIM_FAILED_RETRY_MS), deadline, started_at)
      if refused:
        log.error(  # noqa: TRY400 (the TS logs no error object)
          "Bokio supplier completion parked: its connection is gone or names another account", companyId=company_id, consentId=consent_id, reason=reason
        )
      else:
        log.warning("enrolled company completion deferred", companyId=company_id, reason=reason[:200])
      results.append({"failed": 1, "partial": True})
  return results


async def _park(session: AsyncSession, company_id: str, next_attempt_at: str, deadline: float) -> None:
  try:
    parked = await _set_next_attempt(session, company_id, next_attempt_at, deadline) is None
  except Exception:
    await session.rollback()
    parked = False
  if not parked:
    log.warning("enrolled company stays due", companyId=company_id)


async def _push_back(session: AsyncSession, company_id: str, next_attempt_at: str, deadline: float, started_at: datetime) -> None:
  """A run that got its claim released it, which moved next_attempt_at a minute ahead, so nothing matches here. One whose
  claim failed would stay first in line, and ten such companies filled every run's ten places for good: a refused claim is
  parked until a person acts, any other failure waits an hour behind the companies that can run."""
  try:
    code = await _set_next_attempt(session, company_id, next_attempt_at, deadline, due_by=started_at)
  except Exception:
    await session.rollback()
    return
  if code is not None:
    log.warning("enrolled company stays first in line", companyId=company_id, code=code)
