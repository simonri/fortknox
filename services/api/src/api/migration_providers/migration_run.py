"""What /migrate and /reconcile run: the port of src/extensions/general/arcim-migration/lib/migration-orchestrator.ts, and the
provider-backed repair passes (stubs, PLAN 4.10), each owned by a later import_export chunk.

/migrate imports what a provider's API holds beside the ledger (accounts, balances and vouchers arrive through SIE files) and
the registers, which the background job imports (migration_job_worker): company information, Fortnox's asset register, the
settlement of supplier invoices against their payment vouchers, and the suggested parties of the Kontakter register."""

from collections.abc import Callable, Sequence, Set
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.error_messages import get_provider_resource_forbidden_message
from api.common.js_error import error_message
from api.common.port_stub import PortStub
from api.common.structured_errors import get_error_entry
from api.companies.settings_writer import write_company_settings
from api.invoices.bulk_reconcile_supplier_vouchers import reconcile_supplier_invoice_vouchers
from api.migration_providers import provider_client
from api.migration_providers.entity_mapper import map_company_info
from api.migration_providers.import_assets import FortnoxAssetScopesRequiredError, import_provider_assets
from api.migration_providers.provider_errors import classify_provider_error, fortnox_error_message
from api.parties.suggest import suggest_parties_for_company
from api.vat.vat_number import is_valid_swedish_vat_number, normalize_vat_number

log = structlog.get_logger("extensions/arcim-migration/migration-orchestrator")

_LIB = "src/extensions/general/arcim-migration/lib"


@dataclass(frozen=True, slots=True)
class MigrationOptions:
  consent_id: str
  company_id: str
  user_id: str
  suggest_parties: bool
  grant_proven: bool
  import_company_info: bool
  import_assets: bool
  reconcile_vouchers: bool


FATAL_STEP_ERROR_CODES: Final = frozenset({"PROVIDER_AUTH_EXPIRED", "PROVIDER_LICENSE_MISSING", "PROVIDER_API_MODULE_INACTIVE", "BOKIO_PLAN_NO_API"})
"""Codes that doom every remaining provider call of the run. Going on would fail again on the same cause and then report a
successful run with nothing in it, so they are raised and /migrate answers with the code and its remedy.
PROVIDER_RESOURCE_FORBIDDEN is left out on purpose: the grant answered other calls, only one register is closed."""


async def keep_finished_writes(session: AsyncSession) -> None:
  """What a pass wrote stays, as each of Accounted's own writes did, unless the database refused a statement. Then its
  transaction is lost, and the session is made usable again."""
  try:
    # A lost transaction refuses this; its COMMIT would answer without an error and save nothing.
    await session.execute(text("SELECT 1"))
    await session.commit()
  except SQLAlchemyError:
    await session.rollback()


class _Run:
  """The results so far, and what the run has learned about the grant."""

  def __init__(self, *, grant_proven: bool) -> None:
    self.results: dict[str, Any] = {}
    self.grant_proven = grant_proven
    """Whether a provider call has returned data on this token, so a later 403 is one closed register and not a dead grant.
    Only data proves it: a None company answer can also mean the provider has no such resource, decided before any request,
    and reading it as proof would turn a real auth expiry in the next step into a run that succeeds with empty sections."""

  def step_failed(self, step: str, code: str | None, message: str) -> None:
    self.results.setdefault("stepErrors", []).append({"step": step, "code": code, "message": message})

  def record(self, step: str, error: Exception) -> None:
    """Record a failed step for the result view. A fatal connection failure is raised instead."""
    # Company information is the opening call, so nothing has proven the grant yet, and its 403 is no proof of a dead one: a
    # dead grant says so in the next step, which stays fatal.
    code = classify_provider_error(error, grant_proven=self.grant_proven or step == "companyInfo")
    if code in FATAL_STEP_ERROR_CODES:
      raise error
    if code == "PROVIDER_RESOURCE_FORBIDDEN":
      # The useful half is the provider's own sentence naming the register. Only Fortnox sends one.
      message = get_provider_resource_forbidden_message(fortnox_error_message(error))
    else:
      entry = get_error_entry(code) if code else None
      message = entry.message_sv if entry else f"Leverantören svarade med ett fel: {error_message(error)}"
    self.step_failed(step, code, message)


async def execute_migration(session: AsyncSession, options: MigrationOptions, *, on_progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
  """The MigrationResults under their TS keys. `on_progress` gets `{status, currentStep, progress}`.

  Each step's writes are committed as it ends, so one that fails cannot undo the ones before it."""

  def emit(status: str, progress: int, **extra: Any) -> None:
    if on_progress:
      on_progress({"status": status, **extra, "progress": progress})

  run = _Run(grant_proven=options.grant_proven)
  resolved = await provider_client.resolve_consent(session, options.company_id, options.consent_id)

  try:
    if options.import_company_info:
      emit("fetching", 5, currentStep="Hämtar företagsinformation...")
      try:
        await _import_company_info(session, options, resolved, run)
      except Exception as error:
        log.exception("Failed to import company info")
        run.results["companyInfo"] = {"imported": False}
        run.record("companyInfo", error)
      finally:
        await keep_finished_writes(session)

    # Register metadata only: the values on 12xx came with the SIE file, so this step writes no journal entries.
    if options.import_assets:
      emit("importing", 92, currentStep="Importerar anläggningstillgångar...")
      try:
        assets = await import_provider_assets(session, company_id=UUID(options.company_id), user_id=UUID(options.user_id), consent_id=options.consent_id)
        if assets:
          run.results["assets"] = assets
      except FortnoxAssetScopesRequiredError:
        log.warning("asset register skipped: consent lacks the Fortnox assets scope")
        run.results["assets"] = {"total": 0, "imported": 0, "skipped": 0, "scopesMissing": True}
      except Exception as error:
        log.exception("Failed to import assets")
        run.record("assets", error)
      finally:
        await keep_finished_writes(session)

    # The payment vouchers came with the SIE file and the supplier invoices as open payables with no link to them, so settled
    # ones would show as overdue.
    if options.reconcile_vouchers:
      emit("importing", 95, currentStep="Stämmer av betalningar mot verifikationer...")
      try:
        recon = await reconcile_supplier_invoice_vouchers(session, company_id=options.company_id, user_id=options.user_id)
        counts = {"scanned": recon["scanned"], "autoLinked": recon["autoLinked"], "ambiguous": recon["ambiguous"], "unmatched": recon["unmatched"]}
        run.results["reconciliation"] = counts
        log.info("supplier invoices reconciled to their payment vouchers", **counts)
      except Exception as error:
        log.exception("Failed to reconcile supplier invoice payments")
        run.record("reconciliation", error)
      finally:
        await keep_finished_writes(session)

    # Suggestions only: the user confirms them later.
    if options.suggest_parties:
      try:
        summary = await suggest_parties_for_company(session, options.company_id, options.user_id)
        log.info("party suggestions", created=summary["created"], attached=summary["attached"], skipped=summary["skipped"])
      except Exception:
        log.exception("Failed to suggest parties after migration")
      finally:
        await keep_finished_writes(session)
  except Exception as error:
    emit("failed", 0, error=error_message(error))
    raise
  emit("completed", 100, results=run.results)
  return run.results


async def _import_company_info(session: AsyncSession, options: MigrationOptions, resolved: provider_client.ResolvedConsent, run: _Run) -> None:
  """Fill the company's settings from the provider's company card. Name, org number and VAT number only where empty."""
  info = await provider_client.fetch_company_info_direct(resolved["consent"]["provider"], resolved["accessToken"], resolved.get("providerCompanyId"))
  if not info:
    return
  run.grant_proven = True
  mapped = map_company_info(info)
  found = await session.execute(
    text("SELECT company_name, org_number, vat_number FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": options.company_id}
  )
  row = found.mappings().first()
  existing = dict(row) if row else {}

  updates: dict[str, Any] = {key: mapped[key] for key in ("company_name", "org_number") if not existing.get(key) and mapped[key]}
  if not existing.get("vat_number") and mapped["vat_number"]:
    vat_number = normalize_vat_number(mapped["vat_number"])
    if is_valid_swedish_vat_number(vat_number):
      updates |= {"vat_number": vat_number, "vat_registered": True}
    else:
      # Never the value: it can hold a personnummer.
      log.warning("dropped malformed VAT number", provider=resolved["consent"]["provider"], companyId=options.company_id, normalizedLength=len(vat_number))
  if mapped["fiscal_year_start_month"] != 1:
    updates["fiscal_year_start_month"] = mapped["fiscal_year_start_month"]
  updates |= {key: mapped[key] for key in ("address_line1", "postal_code", "city", "phone", "email") if mapped[key]}

  # Any writer may run the import; the settings are an owner's or admin's. A fill that did not land says so.
  written = await write_company_settings(session, UUID(options.user_id), UUID(options.company_id), updates) if updates else None
  if written is not None and not written.ok:
    run.results["companyInfo"] = {"imported": False}
    run.step_failed("companyInfo", written.code, written.message_sv or "Företagsinformationen kunde inte sparas.")
  else:
    run.results["companyInfo"] = {"imported": True}


async def refresh_migrated_supplier_payment_state(
  session: AsyncSession,
  *,
  company_id: str,
  consent_id: str,
  dry_run: bool,
  exclude_invoice_ids: Sequence[str] = (),
  snapshot: Any = None,
  eligible_invoice_ids: Set[str] | None = None,
) -> dict[str, Any]:
  """The payment state of migrated supplier invoices still open here, from what the provider reports now:
  `{providerInvoices, matched, updated, unchanged, unmatched, ...}`. `snapshot` is a BokioSupplierSnapshot already read
  (complete_bokio_supplier_invoices); `eligible_invoice_ids` narrows the refresh to invoices matched by full identity.

  A real run commits after each invoice it writes: POST /reconcile rolls back what a database error leaves open."""
  raise PortStub(f"{_LIB}/refresh-migrated-payment-state.ts:refreshMigratedSupplierPaymentState")


async def relink_registration_vouchers(session: AsyncSession, *, company_id: str, consent_id: str, dry_run: bool) -> dict[str, Any]:
  """The verifikat that booked each migrated invoice, linked by the voucher reference re-fetched from the provider:
  `{providerInvoices, matched, linked, refNotFetched, ambiguous, amountMismatch, ...}`.

  A real run commits after each invoice it writes: POST /reconcile rolls back what a database error leaves open."""
  raise PortStub(f"{_LIB}/relink-registration-vouchers.ts:relinkRegistrationVouchers")
