"""What /migrate and /reconcile run (stubs, PLAN 4.10): the orchestrator and the provider-backed repair passes of
src/extensions/general/arcim-migration/lib, each owned by a later import_export chunk."""

from collections.abc import Callable, Sequence, Set
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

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


async def execute_migration(session: AsyncSession, options: MigrationOptions, *, on_progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
  """The MigrationResults under their TS keys. `on_progress` gets `{status, currentStep, progress}`."""
  raise PortStub(f"{_LIB}/migration-orchestrator.ts:executeMigration")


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
