"""What a reversal does to the business records outside the ledger, per source type (port of
src/lib/composition/reversal-hooks.ts; contract api.bookkeeping.reversal_hooks). Each hook calls its owner block's
function unchanged; the before phase refuses before a voucher number is spent.

Not wired into api.bookkeeping.engine yet: reverseEntry's use of the list is bookkeeping's (bookkeeping.api.15), and the
engine still calls the rot-rut reclaim sync inline (FOLLOWUPS).
"""

from api.bookkeeping import payment_sync
from api.bookkeeping.reversal_hooks import ReversalHook, ReversalHookContext
from api.closing import asset_component_reversal
from api.expenses import claim_verifikat_reversal
from api.invoices import (
  collections_settlement_reversal,
  counterparty_setoff_reversal,
  customer_loss_reversal,
  invoice_verifikat_reversal,
  migrated_deduction_reversal,
  rot_rut_reclaim_reversal,
)
from api.salary import run_verifikat_reversal
from api.supplier_invoices import registration_reversal


async def _invoice_payment_status_after(ctx: ReversalHookContext) -> None:
  # A correction of a payment verifikat carries its payment rows: they are read by the correction's id, for the invoice
  # its original paid, and without one nothing is reverted. The collections rebook's storno leaves the collected payment
  # rows for the rebook to remove.
  if ctx.corrected_original:
    entry = {"id": ctx.entry["id"], "source_type": ctx.corrected_original["source_type"], "source_id": ctx.corrected_original["source_id"]}
    await payment_sync.sync_invoice_status_from_payment_entry(ctx.session, ctx.company_id, entry, None, {"require_payment_row": True})  # type: ignore[call-arg]
  elif ctx.leave_collected_payment_rows:
    await payment_sync.sync_invoice_status_from_payment_entry(ctx.session, ctx.company_id, ctx.entry, None, {"leave_collected_payment_rows": True})  # type: ignore[call-arg]
  else:
    await payment_sync.sync_invoice_status_from_payment_entry(ctx.session, ctx.company_id, ctx.entry)  # type: ignore[arg-type]


async def _rot_rut_reclaim_after(ctx: ReversalHookContext) -> None:
  await rot_rut_reclaim_reversal.sync_rot_rut_reclaim_after_reversal(ctx.session, ctx.company_id, ctx.entry["id"])


async def _migrated_deduction_before(ctx: ReversalHookContext) -> None:
  await migrated_deduction_reversal.assert_migrated_deduction_reversible(ctx.session, ctx.company_id, ctx.entry)


async def _migrated_deduction_after(ctx: ReversalHookContext) -> None:
  await migrated_deduction_reversal.sync_migrated_deduction_after_reversal(ctx.session, ctx.company_id, ctx.entry)


async def _collections_payout_after(ctx: ReversalHookContext) -> None:
  await collections_settlement_reversal.release_settlement_after_reversal(ctx.company_id, ctx.entry["id"])


async def _customer_loss_before(ctx: ReversalHookContext) -> None:
  await customer_loss_reversal.assert_customer_loss_reversible(ctx.session, ctx.company_id, ctx.entry["id"])


async def _customer_loss_after(ctx: ReversalHookContext) -> None:
  storno = ctx.storno or {}
  await customer_loss_reversal.sync_customer_loss_after_reversal(
    ctx.session, ctx.company_id, ctx.user_id, ctx.entry["id"], {"id": storno["id"], "entry_date": storno["entry_date"]}
  )


async def _counterparty_setoff_before(ctx: ReversalHookContext) -> None:
  await counterparty_setoff_reversal.assert_counterparty_setoff_reversible(ctx.session, ctx.company_id, ctx.entry["id"])


async def _counterparty_setoff_after(ctx: ReversalHookContext) -> None:
  storno = ctx.storno or {}
  await counterparty_setoff_reversal.sync_counterparty_setoff_after_reversal(ctx.session, ctx.company_id, ctx.user_id, ctx.entry["id"], {"id": storno["id"]})


async def _asset_component_replacement_before(ctx: ReversalHookContext) -> None:
  # A nedskrivning or its reversal is a system voucher as well: refused while a later depreciation, write-down or the
  # disposal was planned from the written-down value.
  await asset_component_reversal.assert_component_replacement_reversible(ctx.session, ctx.company_id, ctx.entry["id"])
  await asset_component_reversal.assert_value_adjustment_reversible(ctx.session, ctx.company_id, ctx.entry["id"])


async def _asset_component_replacement_after(ctx: ReversalHookContext) -> None:
  await asset_component_reversal.release_components_after_reversal(ctx.session, ctx.company_id, ctx.entry["id"])


async def _supplier_invoice_registration_before(ctx: ReversalHookContext) -> None:
  await registration_reversal.assert_supplier_invoice_registration_reversible(ctx.session, ctx.company_id, ctx.entry["id"])


async def _supplier_invoice_registration_after(ctx: ReversalHookContext) -> None:
  await registration_reversal.release_supplier_invoice_registration_after_reversal(ctx.session, ctx.company_id, ctx.entry["id"])


async def _customer_invoice_verifikat_before(ctx: ReversalHookContext) -> None:
  await invoice_verifikat_reversal.assert_invoice_verifikat_reversible(ctx.session, ctx.company_id, ctx.entry["id"])


async def _salary_run_verifikat_before(ctx: ReversalHookContext) -> None:
  if ctx.salary_run_correction:
    return
  if ctx.corrected_original:
    await run_verifikat_reversal.assert_corrected_salary_run_verifikat_reversible(ctx.session, ctx.company_id, ctx.corrected_original)
  else:
    await run_verifikat_reversal.assert_salary_run_verifikat_reversible(ctx.session, ctx.company_id, ctx.entry)


async def _expense_claim_verifikat_before(ctx: ReversalHookContext) -> None:
  if ctx.expense_claim_removal:
    return
  await claim_verifikat_reversal.assert_expense_claim_verifikat_reversible(ctx.session, ctx.company_id, ctx.entry["id"])


REVERSAL_HOOKS: tuple[ReversalHook, ...] = (
  # A reversed payment voucher puts the linked invoice or supplier invoice back to its unpaid state (BFL 5 kap 5 §
  # requires the GL reversal; this covers the business state outside it).
  ReversalHook(
    id="invoice-payment-status",
    module="ledger",
    source_types=payment_sync.PAYMENT_SOURCE_TYPES,
    follows_correction=True,
    after_reversal=_invoice_payment_status_after,
  ),
  # A reversed rot_rut_reclaim voucher hands the refused share back to Skatteverket's side.
  ReversalHook(id="rot-rut-reclaim", module="invoicing", source_types=("rot_rut_reclaim",), after_reversal=_rot_rut_reclaim_after),
  # Refused while a begäran holds the invoice; once reversed the deduction is back on 1510.
  ReversalHook(
    id="migrated-deduction",
    module="invoicing",
    source_types=("rot_rut_reclassification",),
    before_reversal=_migrated_deduction_before,
    after_reversal=_migrated_deduction_after,
  ),
  # A reversed collections payout voucher returns the payout to the settlements view to be booked again.
  ReversalHook(id="collections-payout", module="collections", source_types=("collection_settlement",), after_reversal=_collections_payout_after),
  # A kundförlust voucher is undone latest decision first; once reversed, its decision is annulled.
  ReversalHook(
    id="customer-loss",
    module="invoicing",
    source_types=("customer_loss",),
    before_reversal=_customer_loss_before,
    after_reversal=_customer_loss_after,
  ),
  # A kvittning voucher: refused while one of its invoices has been credited or written off since.
  ReversalHook(
    id="counterparty-setoff",
    module="invoicing",
    source_types=("counterparty_setoff",),
    before_reversal=_counterparty_setoff_before,
    after_reversal=_counterparty_setoff_after,
  ),
  # A K3 component replacement voucher (source_type system); any other system voucher finds no component and passes.
  ReversalHook(
    id="asset-component-replacement",
    module="assets",
    source_types=("system",),
    before_reversal=_asset_component_replacement_before,
    after_reversal=_asset_component_replacement_after,
  ),
  # A supplier invoice's registration verifikat: refused while the invoice is credited or has payments.
  ReversalHook(
    id="supplier-invoice-registration",
    module="supplier-invoices",
    source_types=("supplier_invoice_registered",),
    follows_correction=True,
    before_reversal=_supplier_invoice_registration_before,
    after_reversal=_supplier_invoice_registration_after,
  ),
  # A customer invoice's verifikat: refused once the invoice is sent, paid, credited or written off.
  ReversalHook(
    id="customer-invoice-verifikat",
    module="invoicing",
    source_types=("invoice_created",),
    follows_correction=True,
    before_reversal=_customer_invoice_verifikat_before,
  ),
  # A booked salary run's verifikat: refused on its own, since Korrigera lönekörning reverses all of them together.
  ReversalHook(
    id="salary-run-verifikat",
    module="payroll",
    source_types=("salary_payment",),
    follows_correction=True,
    before_reversal=_salary_run_verifikat_before,
  ),
  # An expense claim's verifikat: refused while the claim stands, since Ta bort on the claim reverses it.
  ReversalHook(
    id="expense-claim-verifikat",
    module="expenses",
    source_types=("expense_claim",),
    follows_correction=True,
    before_reversal=_expense_claim_verifikat_before,
  ),
)
