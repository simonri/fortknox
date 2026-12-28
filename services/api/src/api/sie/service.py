"""SIE services. Stubs for the parts other modules need before import_export ports src/lib/import (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db import DBContext, db_context
from api.common.port_stub import PortStub
from api.sie import sie_encoding
from api.sie.account_sync import build_sie_account_rows as build_sie_account_rows
from api.sie.account_sync import sync_mapped_accounts as sync_mapped_accounts
from api.sie.account_vat_treatment import apply_source_vat_codes as apply_source_vat_codes
from api.sie.effective_balances import get_effective_opening_balances as get_effective_opening_balances
from api.sie.import_entries import build_sie_opening_balance_entry as build_sie_opening_balance_entry
from api.sie.import_fiscal_year import ensure_sie_fiscal_period as ensure_sie_fiscal_period
from api.sie.import_fiscal_year import precheck_fiscal_period as precheck_fiscal_period
from api.sie.import_lookup import load_mappings as load_mappings
from api.sie.import_preview import generate_import_preview as generate_import_preview
from api.sie.merge import merge_parsed_sie_files as merge_parsed_sie_files
from api.sie.object_balances import is_valid_registry_code as is_valid_registry_code
from api.sie.register_export import build_register_export as build_register_export
from api.sie.register_export import parse_export_format as parse_export_format
from api.sie.voucher_preparation import prepare_sie_vouchers as prepare_sie_vouchers


async def with_sie_period_read[T](
  session: AsyncSession, company_id: UUID, purpose: Literal["report_export", "vat_submission"], fn: Callable[[], Awaitable[T]]
) -> T:
  """Run `fn` under a ledger read lease: refused with 409 while the company has an unfinished SIE import, and the
  lease is checked to still hold before the result is returned (begin/finish_sie_period_read)."""
  raise PortStub("src/lib/import/sie-period-read.ts:withSIEPeriodRead")


async def mark_entry_as_opening_balance(session: AsyncSession, company_id: UUID, entry_id: UUID) -> dict[str, Any]:
  """The `mark_entry_as_opening_balance(p_company_id, p_entry_id)` RPC (db_objects: import_export, python_service):
  marks a posted manual IB verifikat as the period's opening balance. A signed-in caller that is not a member of the
  company is refused with sqlstate 42501 before any work; the trusted server path (no user) skips that guard and then
  fails on the domain checks (e.g. 'Journal entry not found' for another company's entry)."""
  raise PortStub("function:mark_entry_as_opening_balance")


async def preview_opening_balance_split(session: AsyncSession, company_id: UUID, user_id: UUID, *, fiscal_period_id: UUID) -> dict[str, Any]:
  """The "Dela upp IB per projekt" preview (issue #3313): the IB verifikat's accounts whose previous-year object balances
  (compute_object_closing_balances) would split per accumulating dimension. {ok: True, data: {journal_entry_id,
  source_fiscal_period_id, source_period_closed, accumulating_dimensions, accounts_to_change, can_apply, blocked,
  unresolved_dimensions, dimension_values, fingerprint, ...}} or {ok: False, code, ...}."""
  from api.sie.opening_balance import split_per_project

  return await split_per_project.preview_opening_balance_split(session, company_id, fiscal_period_id=fiscal_period_id)


async def split_opening_balances_per_project(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, fiscal_period_id: UUID, expected_fingerprint: str | None = None, dry_run: bool = False
) -> dict[str, Any]:
  """Split the IB verifikat in place through the bookkeeping engine's inline rättelse
  (api.bookkeeping.service.correct_entry_lines_inline, at most 100 new lines per call). {ok: True, data: {applied,
  accounts_changed, journal_entry_id, lines_struck, lines_added}} or {ok: False, code: 'OB_SPLIT_PERIOD_LOCKED' |
  'OB_SPLIT_FAILED' | ..., details, partialPostedIds}. A dry run writes nothing: {ok: True, dryRun: True, preview}."""
  from api.sie.opening_balance import split_per_project

  return await split_per_project.split_opening_balances_per_project(
    session, company_id, user_id, fiscal_period_id=fiscal_period_id, expected_fingerprint=expected_fingerprint, dry_run=dry_run
  )


async def start_sie_import_job(
  session: AsyncSession,
  company_id: UUID,
  actor: UUID,
  period_id: UUID,
  filename: str,
  file_hash: str,
  manifest: dict[str, Any],
  supersedes_import_id: UUID | None = None,
) -> dict[str, Any]:
  """The `start_sie_import_job(p_company_id, p_actor, p_period_id, p_filename, p_file_hash, p_manifest,
  p_supersedes_import_id)` RPC (db_objects: import_export, python_service): admit an SIE import job and take the
  period's exclusive execution hold; returns the new sie_imports row. Refused with SQLSTATE 55000 while a report read
  lease holds the period; under a lock_timeout it fails with 55P03 behind an uncommitted observer of the period."""
  from api.sie.job_admission import start_sie_import_job as port

  return await port(session, company_id, actor, period_id, filename, file_hash, manifest, supersedes_import_id)


async def acquire_sie_period_read(session: AsyncSession, company_id: UUID, purpose: str) -> UUID:
  """The `acquire_sie_period_read(p_company_id, p_purpose)` RPC (db_objects: import_export, python_service): take a
  report read lease on the company's SIE periods and return its token. Under a lock_timeout it fails with 55P03
  behind an uncommitted import hold."""
  raise PortStub("function:acquire_sie_period_read")


async def finish_sie_period_read(session: AsyncSession, company_id: UUID, token: UUID, require_valid: bool = True) -> None:
  """The `finish_sie_period_read(p_company_id, p_token, p_require_valid)` RPC (db_objects: import_export,
  python_service): release a report read lease."""
  raise PortStub("function:finish_sie_period_read")


async def acknowledge_sie_opening_balance_review(
  session: AsyncSession, company_id: UUID, period_id: UUID, actor: UUID, review_token: str, expected_entry_id: str | None
) -> None:
  """The `acknowledge_sie_opening_balance_review(p_company_id, p_period_id, p_actor, p_review_token,
  p_expected_entry_id)` RPC (db_objects: import_export, python_service): an owner/admin confirms the manual review of a
  SIE import's opening balances for the period, against the exact review snapshot. Raises an error carrying the
  RPC's sqlstate (`sqlstate` attribute, or a DBAPIError's `orig.sqlstate`): 42501 not owner/admin, P0002 period not
  found, 40001/55000/55P03 the snapshot changed or an import holds the period."""
  raise PortStub("function:acknowledge_sie_opening_balance_review")


async def replace_sie_import_job(
  session: AsyncSession,
  company_id: UUID | str,
  actor: UUID | str,
  period_id: UUID | str,
  filename: str,
  file_hash: str,
  manifest: dict[str, Any],
  supersedes_import_id: UUID | str,
) -> dict[str, Any]:
  """The `replace_sie_import_job(p_company_id, p_actor, p_period_id, p_filename, p_file_hash, p_manifest,
  p_supersedes_import_id)` RPC (db_objects: import_export, python_service): Ersätt import, admitting a corrected file that
  waits behind the undo of the import it supersedes; returns the new sie_imports row."""
  from api.sie.job_admission import replace_sie_import_job as port

  return await port(session, company_id, actor, period_id, filename, file_hash, manifest, supersedes_import_id)


async def import_sie_chunk(
  session: AsyncSession, company_id: UUID | str, import_id: str, worker_id: str, attempt: int, phase: Literal["vouchers", "finalize"], chunk_no: int
) -> dict[str, Any] | None:
  """The `import_sie_chunk(p_company_id, p_import_id, p_worker_id, p_attempt, p_phase, p_chunk_no)` RPC (db_objects:
  import_export, python_service): write one chunk of an SIE import job's vouchers (or finalize the job) under its
  execution lease and return the completion receipt (SIEChunkResult). Only api.bookkeeping.engine.commit_sie_import_chunk
  calls it (PLAN 4.3). A refusal raises api.bookkeeping.journal_rpc.RpcError with the SQL's message and SQLSTATE."""
  from api.sie.job_writer import import_sie_chunk as port

  return await port(session, company_id, import_id, worker_id, attempt, phase, chunk_no)


async def write_sie_job_entries(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, period_id: UUID | str, entries: list[dict[str, Any]]
) -> Any:
  """The `write_sie_job_entries(p_company_id, p_user_id, p_fiscal_period_id, p_entries)` RPC (db_objects: import_export,
  python_service), import_sie_chunk's writer: post the prepared entries, numbered per series in payload order, with their
  gaps and correction history, or nothing; `{inserted_entries: [{id, sourceId, series, voucherNumber, sourceType}]}`."""
  from api.sie.job_writer import write_sie_job_entries as port

  return await port(session, company_id, user_id, period_id, entries)


async def prepare_sie_job(session: AsyncSession, job: dict[str, Any], deadline: float) -> bool:
  """prepareSIEJob: the claimed job's preparation until it is sealed; False when `deadline` (epoch ms) came first."""
  from api.sie import job_preparation

  return await job_preparation.prepare_sie_job(session, job, deadline)


async def claim_sie_import_job(session: AsyncSession, worker_id: UUID | str, import_id: UUID | str | None = None) -> dict[str, Any] | None:
  """The `claim_sie_import_job(p_worker_id, p_import_id)` RPC (db_objects: import_export, python_service): take the
  two-minute execution lease of a due SIE job (the oldest, or `import_id`'s) and give it its next attempt. Returns the
  claimed sie_imports row, or None when nothing is due."""
  from api.sie.job_rpc import claim_sie_import_job as port

  return await port(session, worker_id, import_id)


async def save_sie_import_chunk(
  session: AsyncSession, company_id: UUID | str, import_id: UUID | str, worker_id: UUID | str, attempt: int, phase: str, chunk_no: int, payload: Any
) -> None:
  """The `save_sie_import_chunk(p_company_id, p_import_id, p_worker_id, p_attempt, p_phase, p_chunk_no, p_payload)` RPC
  (db_objects: import_export, python_service): store one prepared chunk under the execution lease. Stub (PLAN 4.10),
  needed by bookkeeping.tests.07."""
  from api.sie.job_rpc import save_sie_import_chunk as port

  return await port(session, company_id, import_id, worker_id, attempt, phase, chunk_no, payload)


async def seal_sie_import_preparation(
  session: AsyncSession, company_id: UUID | str, import_id: UUID | str, worker_id: UUID | str, attempt: int, manifest: dict[str, Any], chunks_total: int
) -> None:
  """The `seal_sie_import_preparation(p_company_id, p_import_id, p_worker_id, p_attempt, p_manifest, p_chunks_total)`
  RPC (db_objects: import_export, python_service): seal the prepared chunks and move the job to its vouchers phase."""
  from api.sie.job_rpc import seal_sie_import_preparation as port

  return await port(session, company_id, import_id, worker_id, attempt, manifest, chunks_total)


async def set_sie_import_audit_mode(
  session: AsyncSession, company_id: UUID | str, import_id: UUID | str, worker_id: UUID | str, attempt: int, mode: str
) -> None:
  """The `set_sie_import_audit_mode(p_company_id, p_import_id, p_worker_id, p_attempt, p_mode)` RPC (db_objects:
  import_export, python_service): one audit row per verifikat, or one compact row per chunk (`chunk`)."""
  from api.sie.job_rpc import set_sie_import_audit_mode as port

  return await port(session, company_id, import_id, worker_id, attempt, mode)


async def complete_sie_import_job(
  session: AsyncSession,
  company_id: UUID | str,
  import_id: UUID | str,
  worker_id: UUID | str,
  attempt: int,
  result: dict[str, Any],
  documentation: dict[str, Any],
) -> None:
  """The `complete_sie_import_job(p_company_id, p_import_id, p_worker_id, p_attempt, p_result, p_documentation)` RPC
  (db_objects: import_export, python_service): complete the job and release its fiscal year."""
  from api.sie.job_rpc import complete_sie_import_job as port

  return await port(session, company_id, import_id, worker_id, attempt, result, documentation)


async def start_sie_append_job(
  session: AsyncSession,
  company_id: UUID | str,
  actor: UUID | str,
  period_id: UUID | str,
  filename: str,
  file_hash: str,
  manifest: dict[str, Any],
  base_import_id: UUID | str,
) -> dict[str, Any]:
  """The `start_sie_append_job(p_company_id, p_actor, p_period_id, p_filename, p_file_hash, p_manifest,
  p_base_import_id)` RPC (db_objects: import_export, python_service): admit an import that adds to the year's completed
  one; returns the new sie_imports row."""
  from api.sie.job_admission import start_sie_append_job as port

  return await port(session, company_id, actor, period_id, filename, file_hash, manifest, base_import_id)


async def request_sie_import_undo(
  session: AsyncSession,
  company_id: UUID | str,
  import_id: UUID | str,
  actor: UUID | str,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> dict[str, Any]:
  """The `request_sie_import_undo(p_company_id, p_import_id, p_actor, p_actor_type, p_actor_label)` RPC (db_objects:
  import_export, python_service): Ångra import, re-arming the job in its undo phase; returns the sie_imports row."""
  from api.sie.job_admission import request_sie_import_undo as port

  return await port(session, company_id, import_id, actor, actor_type, actor_label)


async def resume_sie_import_job(session: AsyncSession, company_id: UUID | str, import_id: UUID | str, actor: UUID | str) -> dict[str, Any]:
  """The `resume_sie_import_job(p_company_id, p_import_id, p_actor)` RPC (db_objects: import_export, python_service): clear
  the wait before the next attempt and reconcile the job; returns the sie_imports row (unchanged for a finished job). A
  refusal raises api.bookkeeping.journal_rpc.RpcError."""
  from api.sie.job_admission import resume_sie_import_job as port

  return await port(session, company_id, import_id, actor)


async def stop_sie_import_job(
  session: AsyncSession, company_id: UUID | str, import_id: UUID | str, worker_id: UUID | str, attempt: int, reason: str
) -> Literal["failed", "paused"]:
  """The `stop_sie_import_job(p_company_id, p_import_id, p_worker_id, p_attempt, p_reason)` RPC (db_objects:
  import_export, python_service; 20261122224500): end a run no retry can pass, under its lease. A job that booked
  nothing fails and gives its year back; one with booked verifikat is paused with no automatic attempt and keeps its
  hold for Ångra. A refusal raises api.bookkeeping.journal_rpc.RpcError: 22023 without a reason, 55000 for a stale lease
  or attempt."""
  from api.sie.job_rpc import stop_sie_import_job as port

  return await port(session, company_id, import_id, worker_id, attempt, reason)


async def undo_sie_import_chunk(session: AsyncSession, company_id: UUID | str, import_id: str, worker_id: str, attempt: int) -> dict[str, Any] | None:
  """The `undo_sie_import_chunk(p_company_id, p_import_id, p_worker_id, p_attempt)` RPC (db_objects: import_export,
  python_service): reverse one chunk of an SIE import's vouchers and commit its receipt under the execution lease.
  Returns {reversed, done}. Only api.bookkeeping.engine.reverse_sie_import_chunk calls it. A refusal raises
  api.bookkeeping.journal_rpc.RpcError with the SQL's message and SQLSTATE."""
  from api.sie.job_writer import undo_sie_import_chunk as port

  return await port(session, company_id, import_id, worker_id, attempt)


async def undo_sie_duplicate_repair_chunk(session: AsyncSession, company_id: UUID | str, import_id: str, worker_id: str, attempt: int) -> dict[str, Any] | None:
  """The `undo_sie_duplicate_repair_chunk(p_company_id, p_import_id, p_worker_id, p_attempt)` RPC (db_objects:
  import_export, python_service; it sets app.sie_repair_job with SET LOCAL): undo one chunk of a duplicate-repair job.
  Returns {reversed, done}. Only api.bookkeeping.engine.reverse_sie_import_chunk calls it. A refusal raises
  api.bookkeeping.journal_rpc.RpcError with the SQL's message and SQLSTATE."""
  from api.sie.job_writer import undo_sie_duplicate_repair_chunk as port

  return await port(session, company_id, import_id, worker_id, attempt)


async def commit_opening_balance_replacement(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: str,
  expected_old_entry_id: str,
  user_id: UUID | str,
  entry_date: str,
  description: str,
  voucher_series: str,
  lines: list[dict[str, Any]],
  *,
  event_ids: list[str | None] | None = None,
  event_mode: str | None = None,
) -> list[dict[str, Any]]:
  """The `commit_opening_balance_replacement(p_company_id, p_period_id, p_expected_old_entry_id, p_user_id,
  p_entry_date, p_description, p_voucher_series, p_lines, p_actor_type, p_actor_label, p_event_ids,
  p_event_mode)` RPC (db_objects: import_export,
  python_service): under the period row lock, compare-and-swap on the period's IB pointer, post the new IB voucher and a
  storno of the old one, mark the old one reversed and move the pointer, in one transaction. `lines` are the engine's
  journal_entry_lines values (buildLineValues: account_number, account_id, debit_amount, credit_amount, currency,
  amount_in_currency, exchange_rate, line_description, tax_code, dimensions). The actor is the run_with_actor() scope.
  `event_ids` (by position: the new IB, the storno) and `event_mode` are linked to the two drafts through
  api.common.business_event_links before a number is drawn.
  Returns [{new_entry_id, storno_entry_id, new_voucher_number, storno_voucher_number}]. Only
  api.bookkeeping.engine.replace_opening_balance_entry calls it (PLAN 4.3). A refusal raises
  api.bookkeeping.journal_rpc.RpcError with the SQL's message and SQLSTATE."""
  from api.sie.opening_balance.replacement import commit_opening_balance_replacement as port

  return await port(
    session,
    company_id,
    period_id,
    expected_old_entry_id,
    user_id,
    entry_date,
    description,
    voucher_series,
    lines,
    event_ids=event_ids,
    event_mode=event_mode,
  )


def ledger_claims(cash_accounts: list[dict[str, Any]], connection_id: str | None = None) -> dict[str, Any]:
  """src/lib/onboarding-books/ledger.ts ledgerClaims: the onboarding ledger preview's view of the company's
  cash_accounts rows for a connection being set up: `{used, connected, holders}`. Stub (PLAN 4.10), needed by
  banking.api.06 (cash-accounts service.test.ts "the onboarding preview hands out what the server would")."""
  raise PortStub("src/lib/onboarding-books/ledger.ts:ledgerClaims")


def allocate_ledgers(
  ticked: list[dict[str, Any]],
  used: Any,
  picks: dict[str, str] | None = None,
  connected: Any = None,
  chart: Any = (),
  holders: Any = (),
) -> dict[str, str]:
  """src/lib/onboarding-books/ledger.ts allocateLedgers: uid -> the ledger the onboarding preview proposes for each
  ticked bank account, on the server's slot rule. Stub (PLAN 4.10), needed by banking.api.06."""
  raise PortStub("src/lib/onboarding-books/ledger.ts:allocateLedgers")


async def apply_invoice_delivery_provider_status(
  session: AsyncSession, provider: str, provider_message_id: str, status: str, occurred_at: datetime | None, detail: str | None
) -> UUID | None:
  """The `apply_invoice_delivery_provider_status(p_provider, p_provider_message_id, p_status, p_occurred_at, p_detail)`
  RPC (db_objects: import_export, python_service; 20260724160000): record a provider outcome (delivered, delayed,
  bounced, complained, ...) on the sent email delivery with that provider message id, never downgrading an observed
  failure on a late or repeated report (invoice_delivery_provider_status_rank). None when no tracked delivery matches;
  an unsupported status is refused ('unsupported invoice delivery provider status'). Server path only. Stub (PLAN
  4.10), needed by invoicing.api.06 (invoice-deliveries.pg)."""
  raise PortStub("function:apply_invoice_delivery_provider_status")


async def apply_invoice_delivery_provider_event(
  session: AsyncSession,
  provider: str,
  provider_message_id: str,
  status: str,
  occurred_at: datetime | None,
  detail: str | None,
  recipient_addresses: list[str] | None,
) -> UUID | None:
  """The `apply_invoice_delivery_provider_event(p_provider, p_provider_message_id, p_status, p_occurred_at, p_detail,
  p_recipient_addresses)` RPC (db_objects: import_export, python_service; 20260803224000), called by the email
  provider webhook: apply_invoice_delivery_provider_status, then the same outcome on each matching To/CC position
  (`to:<n>`/`cc:<n>` in provider_recipient_statuses, lower(btrim()) address match), never downgrading one; BCC and
  unknown addresses are ignored. Stub (PLAN 4.10), needed by invoicing.api.06 (invoice-deliveries.pg)."""
  raise PortStub("function:apply_invoice_delivery_provider_event")


async def apply_invoice_reminder_provider_status(
  session: AsyncSession, provider: str, provider_message_id: str, status: str, occurred_at: datetime | None, detail: str | None
) -> UUID | None:
  """The `apply_invoice_reminder_provider_status(p_provider, p_provider_message_id, p_status, p_occurred_at, p_detail)`
  RPC (db_objects: import_export, python_service): record a provider outcome on the sent invoice reminder with that
  provider message id. None when no reminder matches. Stub (PLAN 4.10), needed by platform.api.09
  (api.mailer.delivery_reports)."""
  raise PortStub("function:apply_invoice_reminder_provider_status")


def validate_sie_file(parsed: Any) -> dict[str, Any]:
  raise PortStub("src/lib/import/sie-parser.ts:validateSIEFile")


def _operation(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Any) -> Any:
  from api.bookkeeping.fiscal_year_service import OperationContext

  return OperationContext(session=session, company_id=UUID(str(company_id)), user_id=UUID(str(user_id)), log=log)


async def set_opening_balances(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Any, input_: dict[str, Any]) -> Any:
  """setOpeningBalances(ctx, {fiscal_period_id, lines, description?}) (api.sie.opening_balance.service): the year's ingående
  balans verifikat as an operation outcome, data `{journal_entry_id, voucher_series, voucher_number, lines_created,
  total_debit, total_credit, ...}`."""
  from api.sie.opening_balance.service import set_opening_balances as port

  return await port(_operation(session, company_id, user_id, log), input_)


async def correct_opening_balances(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Any, input_: dict[str, Any]) -> Any:
  """correctOpeningBalances(ctx, {fiscal_period_id, lines, cascade}) (api.sie.opening_balance.service): replace the year's
  IB with a corrected one and a storno of the old, and with `cascade` the later years' too (`data.cascade: {corrected,
  skipped}`)."""
  from api.sie.opening_balance.service import correct_opening_balances as port

  return await port(_operation(session, company_id, user_id, log), input_)


async def cascade_opening_balance_correction(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, *, base_period_start: str, deltas: dict[str, Any], lock_date: str | None, log: Any
) -> dict[str, Any]:
  """cascadeOpeningBalanceCorrection in its storno mode (api.sie.opening_balance.cascade): carry per-account IB deltas into
  every later year's IB; `{corrected: [...], skipped: [...]}`."""
  from api.sie.opening_balance.cascade import cascade_opening_balance_correction as port

  corrected = await port(session, UUID(str(company_id)), UUID(str(user_id)), base_period_start=base_period_start, deltas=deltas, lock_date=lock_date, log=log)
  return dict(corrected)


async def acknowledge_opening_balance_review(ctx: Any, input_: dict[str, Any], *, dry_run: bool) -> Any:
  """Confirm the year's open opening-balance review, or on a dry run preview it (lib/import/opening-balance/review.ts).
  `input_`: fiscal_period_id, review_token, opening_balance_entry_id. Answers an OperationOutcome: data
  `{fiscal_period_id, period_name, reviewed}`, or a failure coded OB_PERIOD_NOT_FOUND, OB_REVIEW_NOT_PENDING,
  OB_REVIEW_CHANGED, OB_REVIEW_IMPORT_RUNNING or FORBIDDEN; a database failure that is not a refusal raises."""
  raise PortStub("src/lib/import/opening-balance/review.ts:acknowledgeOpeningBalanceReview")


async def sign_sie_files_url(storage_path: str, expires_in_seconds: int) -> tuple[str | None, str | None]:
  """`storage.from('sie-files').createSignedUrl(path, ttl)`: (signed URL, None) or (None, the storage error). The SIE
  import's own archive, where an SIE arrival's original stays. Stub (PLAN 4.10), needed by documents.api.07
  (intake/arrivals summariseArrivals); until import_export ports the archive an SIE original is answered unsigned."""
  raise PortStub("storage:sie-files createSignedUrl")


async def previous_year_has_bookkeeping(session: AsyncSession, company_id: UUID | str, period_start: str) -> bool:
  """src/lib/import/opening-balance/sie-file.ts previousYearHasBookkeeping: whether the year ending the day before
  `period_start` holds a posted verifikat that is not a storno. Stub (PLAN 4.10), needed by bookkeeping.delta.24."""
  raise PortStub("src/lib/import/opening-balance/sie-file.ts:previousYearHasBookkeeping")


async def read_sie_file_opening_balance(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any] | None:
  """src/lib/import/opening-balance/sie-file.ts readSIEFileOpeningBalance: the ingående balanser the year's own SIE file
  stated and its continuation import did not book, `{import_id, filename, lines, total_debit, total_credit}`, or None.
  Stub (PLAN 4.10), needed by bookkeeping.api.13."""
  raise PortStub("src/lib/import/opening-balance/sie-file.ts:readSIEFileOpeningBalance")


def parse_sie_file(content: str) -> Any:
  """src/lib/import/sie-parser.ts parseSIEFile: the ParsedSIEFile as a dict under its TS keys ({header, accounts, vouchers,
  openingBalances, ..., stats, issues}), a voucher's `date` as a date or None. Stub (PLAN 4.10), needed by import_export.api.01 and closing.api.02."""
  raise PortStub("src/lib/import/sie-parser.ts:parseSIEFile")


def decode_sie_file(data: bytes) -> str:
  """src/lib/import/sie-parser.ts decodeBuffer(buffer, detectEncoding(buffer)): the file as text, whichever of CP437,
  UTF-8 and Windows-1252 it is in."""
  return sie_encoding.decode_sie(data, sie_encoding.detect_sie_encoding(data))


def suggest_sie_mappings(
  parsed: Any, targets: list[dict[str, Any]], stored: list[dict[str, Any]] | None = None, accounts: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
  """src/lib/import/sie-preview-mappings.ts suggestSIEMappings: {mappings: AccountMapping[], ...} for `accounts` (the
  parsed file's own when left out). Stub (PLAN 4.10), needed by import_export.api.01."""
  raise PortStub("src/lib/import/sie-preview-mappings.ts:suggestSIEMappings")


def validate_sie_job_input(content: str, parsed: Any, mappings: list[dict[str, Any]], options: dict[str, Any]) -> None:
  """src/lib/import/sie-jobs.ts validateSIEJobInput: raises SIEJobValidationError (api.sie.import_jobs) for a file or a
  mapping no job may start on."""
  from api.sie.job_validation import validate_sie_job_input as port

  port(content, parsed, mappings, options)


def detect_sie_encoding(data: bytes) -> str:
  """src/lib/import/sie-parser.ts detectEncoding: the encoding decode_sie_file reads the file in, as the preview names it
  ('cp437', 'utf8' or 'windows1252')."""
  return sie_encoding.detect_sie_encoding(data)


async def diagnose_opening_balance_continuity(
  session: AsyncSession, company_id: UUID, parsed: Any, mappings: list[dict[str, Any]], *, replaces_import_id: str | None = None
) -> dict[str, Any] | None:
  """src/lib/import/sie-continuity.ts diagnoseOpeningBalanceContinuity: what the file's year will open on in the books
  against its #IB, under the TS keys; None for a file without a year or when a read fails. Stub (PLAN 4.10), needed by
  import_export.api.01."""
  raise PortStub("src/lib/import/sie-continuity.ts:diagnoseOpeningBalanceContinuity")


def build_theater_model(parsed: Any) -> dict[str, Any]:
  """src/lib/import/theater-model.ts buildTheaterModel: the TheaterModel dict, under its TS keys. Stub (PLAN 4.10), needed
  by import_export.api.02."""
  raise PortStub("src/lib/import/theater-model.ts:buildTheaterModel")


def sie_accounts_offered_for_mapping(accounts: list[dict[str, Any]], files: list[Any]) -> list[dict[str, Any]]:
  """src/lib/import/sie-amounts-without-target.ts sieAccountsOfferedForMapping: every account except a source-system one
  (0xxx) that carries no amount in any of the files."""
  from api.sie.amounts_without_target import sie_accounts_offered_for_mapping as port

  return port(accounts, files)


async def submit_sie_job(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  content: str,
  mappings: list[dict[str, Any]],
  options: dict[str, Any],
  original_file: Any = None,
  source: Literal["sie_file", "provider_migration"] = "sie_file",
  arrival: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """src/lib/import/sie-jobs.ts submitSIEJob: validate, archive and admit the import; the sie_imports row. `original_file`
  is an api.sie.intake.SIERequestFile, `arrival` the door the file came through (SIEArrivalDoor, under its TS keys).
  A refusal raises api.sie.import_jobs' SIEJobValidationError or
  SIEJobDatabaseError."""
  from api.sie.job_submission import submit_sie_job as port

  return await port(session, company_id, user_id, content, mappings, options, original_file, source, arrival)


async def run_sie_worker(import_id: str | None = None) -> dict[str, Any]:
  """runSIEWorker: run due import jobs, or `import_id` alone, `{jobs, chunks}`, in a session of its own on which every step
  commits."""
  from api.sie import job_worker
  from api.worker import AsyncSessionMaker

  with db_context(DBContext(actor_type="cron", actor_label="sie-import-worker")):
    async with AsyncSessionMaker() as session:
      return await job_worker.run_sie_worker(session, import_id=import_id)


async def sweep_bank_rows_after_sie_import(session: AsyncSession, job: dict[str, Any]) -> dict[str, Any] | None:
  """src/lib/import/sie-post-import-sweep.ts sweepBankRowsAfterSIEImport: match the company's bank rows with a completed
  import's verifikat, once per import; the receipt, or None. Stub (PLAN 4.10), needed by import_export.api.11."""
  raise PortStub("src/lib/import/sie-post-import-sweep.ts:sweepBankRowsAfterSIEImport")


async def read_sie_undo_lock_refusal(session: AsyncSession, company_id: UUID | str, import_id: UUID | str) -> str | None:
  """src/lib/import/sie-period-read.ts readSIEUndoLockRefusal (sie_undo_lock_refusal): the refusal the undo of an import
  would get for a closed or locked year or a lock date, None when nothing is locked. Stub (PLAN 4.10), needed by
  import_export.api.11's dry runs."""
  raise PortStub("src/lib/import/sie-period-read.ts:readSIEUndoLockRefusal")


async def run_pending_sie_bank_sweeps() -> dict[str, int]:
  """src/lib/import/sie-post-import-sweep.ts runPendingSIEBankSweeps, in sessions of its own: finish the bank sweep of
  completed imports without a finished receipt, `{considered, swept}`. Never raises. Stub (PLAN 4.10), needed by
  import_export.api.01."""
  raise PortStub("src/lib/import/sie-post-import-sweep.ts:runPendingSIEBankSweeps")


RUN_WORKER_ACTOR = "sie.run_import"


def run_sie_worker_after_commit(import_id: UUID | str) -> None:
  """The TS's after(() => runSIEWorker({importId})): a worker job sent once the request has committed. The minute cron
  picks up an import whose job is lost."""
  from api.worker import enqueue_job

  enqueue_job(RUN_WORKER_ACTOR, str(import_id))


async def attach_bg_max_deposits(session: AsyncSession, *, company_id: UUID, user_id: UUID, deposits: list[dict[str, Any]], apply: bool) -> dict[str, Any]:
  """src/lib/import/bgmax/attach.ts attachBgMaxDeposits: the bank rows that are these deposits take their payments as parts,
  each invoice suggested by its OCR. The AttachSummary: {deposits, payments, matched_deposits, matched_payments,
  suggested_payments, ready_rows, no_row, ambiguous, outcomes: [{status, date, amount, ...}] parallel to `deposits`}.
  Stub (PLAN 4.10), needed by invoicing.api.15."""
  raise PortStub("src/lib/import/bgmax/attach.ts:attachBgMaxDeposits")


async def read_sie_job_source(session: AsyncSession, job: Any) -> str:
  """readSIEJobSource: the text of the job's archived file (company_id, file_storage_path, file_hash)."""
  from api.sie import intake

  return await intake.read_sie_job_source(job)


def apply_sie_fiscal_year(parsed: Any, period: Any) -> None:
  """applySIEFiscalYear: a file without #RAR takes the year its job was admitted to (`{start, end}`)."""
  if period and not (parsed["stats"].get("fiscalYearStart") and parsed["stats"].get("fiscalYearEnd")):
    from api.sie import fiscal_year

    fiscal_year.apply_sie_fiscal_year(parsed, period["start"], period["end"])
