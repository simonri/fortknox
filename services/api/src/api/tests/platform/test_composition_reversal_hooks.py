"""Port of src/lib/composition/__tests__/reversal-hooks.test.ts.

The leaves are replaced on their owner modules (the TS's vi.mock of each leaf file); most are PortStubs until their
owners land, so these cases pin the wiring, not the leaves. The TS's import scan covers type-only imports out; here the
contract module api.bookkeeping.reversal_hooks is a runtime import of the composition file, so it is expected beside the
leaves. moduleForLibPath has no port yet: the owner of each leaf folder is spelled out from lib/modules/manifest.ts's
libFolders at f55bc8614.
"""

import dataclasses
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.bookkeeping import payment_sync
from api.bookkeeping.reversal_hooks import REVERSAL_MIRROR_REQUIRED, ReversalHook, ReversalHookContext, select_correction_reversal_hooks
from api.closing import asset_component_reversal
from api.common.composition.reversal_hooks import REVERSAL_HOOKS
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
from api.tests.platform.composition_helpers import api_imports, is_frozen, reaches

pytestmark = pytest.mark.asyncio

COMPOSITION = "api.common.composition.reversal_hooks"
CONTRACT = "api.bookkeeping.reversal_hooks"
ENGINE = "api.bookkeeping.engine"
INIT = "api.common.init"

HOOK_LEAVES: dict[str, str] = {
  "invoice-payment-status": "api.bookkeeping.payment_sync",
  "rot-rut-reclaim": "api.invoices.rot_rut_reclaim_reversal",
  "migrated-deduction": "api.invoices.migrated_deduction_reversal",
  "collections-payout": "api.invoices.collections_settlement_reversal",
  "customer-loss": "api.invoices.customer_loss_reversal",
  "counterparty-setoff": "api.invoices.counterparty_setoff_reversal",
  "asset-component-replacement": "api.closing.asset_component_reversal",
  "supplier-invoice-registration": "api.supplier_invoices.registration_reversal",
  "customer-invoice-verifikat": "api.invoices.invoice_verifikat_reversal",
  "salary-run-verifikat": "api.salary.run_verifikat_reversal",
  "expense-claim-verifikat": "api.expenses.claim_verifikat_reversal",
}

# The TS leaf's lib folder for each hook, and the module lib/modules/manifest.ts's libFolders gives that folder.
LEAF_OWNERS: dict[str, tuple[str, str]] = {
  "invoice-payment-status": ("bookkeeping", "ledger"),
  "rot-rut-reclaim": ("invoices", "invoicing"),
  "migrated-deduction": ("invoices", "invoicing"),
  "collections-payout": ("collections", "collections"),
  "customer-loss": ("customer-loss", "invoicing"),
  "counterparty-setoff": ("invoices", "invoicing"),
  "asset-component-replacement": ("bokslut/assets", "assets"),
  "supplier-invoice-registration": ("supplier-invoices", "supplier-invoices"),
  "customer-invoice-verifikat": ("invoices", "invoicing"),
  "salary-run-verifikat": ("salary", "payroll"),
  "expense-claim-verifikat": ("expenses", "expenses"),
}

KNOWN_UNMIRRORED: dict[str, str] = {
  "rot_rut_payout": "rot_rut_payout_requests.settlement_journal_entry_id",
  "expense_payout": "expense_payout_batches.journal_entry_id, expense_claims.status paid",
  "pos_daily_sales": "pos_sales_days.journal_entry_id",
  "stripe_payout": "stripe_payouts.journal_entry_id, status booked",
  "webshop_order": "webshop_orders.journal_entry_id",
  "credit_note": "invoices.journal_entry_id (the credit note row)",
  "supplier_credit_note": "supplier_invoices.registration_journal_entry_id (the credit note row)",
  "accrual": "accrual_schedule_installments.journal_entry_id, status posted",
}

SESSION: Any = {"sentinel": "client"}
STORNO = {"id": "storno-1", "entry_date": "2026-10-20"}


def covered(source_type: str) -> list[ReversalHook]:
  return [hook for hook in REVERSAL_HOOKS if source_type in hook.source_types]


def hook(hook_id: str) -> ReversalHook:
  return next(h for h in REVERSAL_HOOKS if h.id == hook_id)


@pytest.fixture
def leaves(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
  owners: dict[str, Any] = {
    "sync_invoice_status_from_payment_entry": payment_sync,
    "sync_rot_rut_reclaim_after_reversal": rot_rut_reclaim_reversal,
    "assert_migrated_deduction_reversible": migrated_deduction_reversal,
    "sync_migrated_deduction_after_reversal": migrated_deduction_reversal,
    "release_settlement_after_reversal": collections_settlement_reversal,
    "assert_customer_loss_reversible": customer_loss_reversal,
    "sync_customer_loss_after_reversal": customer_loss_reversal,
    "assert_counterparty_setoff_reversible": counterparty_setoff_reversal,
    "sync_counterparty_setoff_after_reversal": counterparty_setoff_reversal,
    "assert_component_replacement_reversible": asset_component_reversal,
    "assert_value_adjustment_reversible": asset_component_reversal,
    "release_components_after_reversal": asset_component_reversal,
    "assert_supplier_invoice_registration_reversible": registration_reversal,
    "release_supplier_invoice_registration_after_reversal": registration_reversal,
    "assert_invoice_verifikat_reversible": invoice_verifikat_reversal,
    "assert_salary_run_verifikat_reversible": run_verifikat_reversal,
    "assert_corrected_salary_run_verifikat_reversible": run_verifikat_reversal,
    "assert_expense_claim_verifikat_reversible": claim_verifikat_reversal,
  }
  mocks: dict[str, AsyncMock] = {}
  for name, owner in owners.items():
    mocks[name] = AsyncMock(return_value={"released": True} if name == "release_settlement_after_reversal" else None)
    monkeypatch.setattr(owner, name, mocks[name])
  return mocks


class TestCompleteness:
  async def test_covers_every_source_type_in_reversal_mirror_required(self) -> None:
    assert [t for t in REVERSAL_MIRROR_REQUIRED if not covered(t)] == []

  async def test_covers_only_required_source_types(self) -> None:
    assert [t for h in REVERSAL_HOOKS for t in h.source_types if t not in REVERSAL_MIRROR_REQUIRED] == []

  async def test_runs_at_most_one_before_reversal_and_at_most_one_hook_per_source_type(self) -> None:
    for t in REVERSAL_MIRROR_REQUIRED:
      assert len([h for h in covered(t) if h.before_reversal]) <= 1, t
      assert len(covered(t)) == 1, t

  async def test_gives_every_hook_a_unique_kebab_case_id_a_source_type_and_a_phase(self) -> None:
    import re

    ids = [h.id for h in REVERSAL_HOOKS]
    assert len(set(ids)) == len(ids)
    assert is_frozen(REVERSAL_HOOKS)
    for h in REVERSAL_HOOKS:
      assert re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", h.id)
      assert len(h.source_types) > 0, h.id
      assert bool(h.before_reversal or h.after_reversal), h.id

  async def test_keeps_the_payment_hook_on_exactly_the_payment_source_types(self) -> None:
    assert list(hook("invoice-payment-status").source_types) == list(payment_sync.PAYMENT_SOURCE_TYPES)

  @pytest.mark.needs_stub("api.bookkeeping.voucher_owner.VOUCHER_OWNER_SOURCES")
  async def test_classifies_every_source_type_the_voucher_owner_names_as_mirrored_or_known_unmirrored(self) -> None:
    import importlib

    voucher_owner_sources: dict[str, Any] = importlib.import_module("api.bookkeeping.voucher_owner").VOUCHER_OWNER_SOURCES  # bookkeeping.api.17
    unclassified = [t for t in voucher_owner_sources if t not in ("year_end", "system") and t not in KNOWN_UNMIRRORED and t not in REVERSAL_MIRROR_REQUIRED]
    assert unclassified == []

  async def test_lists_the_known_unmirrored_source_types_apart_from_the_mirrored_ones(self) -> None:
    for t in KNOWN_UNMIRRORED:
      assert t not in REVERSAL_MIRROR_REQUIRED, f"{t} has a hook: take it off KNOWN_UNMIRRORED"
      assert covered(t) == [], t


class TestOwnership:
  async def test_names_a_leaf_for_every_hook_and_the_composition_file_imports_exactly_those_leaves(self) -> None:
    assert sorted(HOOK_LEAVES) == sorted(h.id for h in REVERSAL_HOOKS)
    assert sorted(api_imports(COMPOSITION) - {CONTRACT}) == sorted(set(HOOK_LEAVES.values()))

  async def test_declares_as_hook_module_the_module_that_owns_the_leaf_the_hook_calls(self) -> None:
    for h in REVERSAL_HOOKS:
      assert h.module == LEAF_OWNERS[h.id][1], h.id


def _ctx(**changes: Any) -> ReversalHookContext:
  entry = {"id": "entry-1", "source_type": "invoice_paid", "source_id": "invoice-1", "lines": []}
  base = ReversalHookContext(session=SESSION, company_id="company-1", user_id="user-1", entry=entry, storno=STORNO)
  return dataclasses.replace(base, **changes)


class TestEachHookWrapsItsFunctionUnchanged:
  async def test_invoice_payment_status_after_only(self, leaves: dict[str, AsyncMock]) -> None:
    ctx = _ctx()
    assert hook("invoice-payment-status").before_reversal is None
    await hook("invoice-payment-status").after_reversal(ctx)  # type: ignore[misc]
    leaves["sync_invoice_status_from_payment_entry"].assert_awaited_once_with(SESSION, "company-1", ctx.entry)

  async def test_invoice_payment_status_the_collections_rebook_storno_leaves_the_collected_payment_rows(self, leaves: dict[str, AsyncMock]) -> None:
    ctx = _ctx(leave_collected_payment_rows=True)
    await hook("invoice-payment-status").after_reversal(ctx)  # type: ignore[misc]
    leaves["sync_invoice_status_from_payment_entry"].assert_awaited_once_with(SESSION, "company-1", ctx.entry, None, {"leave_collected_payment_rows": True})

  async def test_rot_rut_reclaim_after_only(self, leaves: dict[str, AsyncMock]) -> None:
    assert hook("rot-rut-reclaim").before_reversal is None
    await hook("rot-rut-reclaim").after_reversal(_ctx())  # type: ignore[misc]
    leaves["sync_rot_rut_reclaim_after_reversal"].assert_awaited_once_with(SESSION, "company-1", "entry-1")

  async def test_migrated_deduction_assert_before_sync_after(self, leaves: dict[str, AsyncMock]) -> None:
    ctx = _ctx()
    await hook("migrated-deduction").before_reversal(ctx)  # type: ignore[misc]
    leaves["assert_migrated_deduction_reversible"].assert_awaited_once_with(SESSION, "company-1", ctx.entry)
    leaves["sync_migrated_deduction_after_reversal"].assert_not_awaited()
    await hook("migrated-deduction").after_reversal(ctx)  # type: ignore[misc]
    leaves["sync_migrated_deduction_after_reversal"].assert_awaited_once_with(SESSION, "company-1", ctx.entry)

  async def test_collections_payout_after_only(self, leaves: dict[str, AsyncMock]) -> None:
    assert hook("collections-payout").before_reversal is None
    await hook("collections-payout").after_reversal(_ctx())  # type: ignore[misc]
    leaves["release_settlement_after_reversal"].assert_awaited_once_with("company-1", "entry-1")

  async def test_customer_loss_assert_before_sync_with_the_actor_and_the_storno_after(self, leaves: dict[str, AsyncMock]) -> None:
    await hook("customer-loss").before_reversal(_ctx())  # type: ignore[misc]
    leaves["assert_customer_loss_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")
    leaves["sync_customer_loss_after_reversal"].assert_not_awaited()
    await hook("customer-loss").after_reversal(_ctx())  # type: ignore[misc]
    leaves["sync_customer_loss_after_reversal"].assert_awaited_once_with(SESSION, "company-1", "user-1", "entry-1", STORNO)

  async def test_counterparty_setoff_assert_before_sync_with_the_actor_and_the_storno_after(self, leaves: dict[str, AsyncMock]) -> None:
    await hook("counterparty-setoff").before_reversal(_ctx())  # type: ignore[misc]
    leaves["assert_counterparty_setoff_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")
    leaves["sync_counterparty_setoff_after_reversal"].assert_not_awaited()
    await hook("counterparty-setoff").after_reversal(_ctx())  # type: ignore[misc]
    leaves["sync_counterparty_setoff_after_reversal"].assert_awaited_once_with(SESSION, "company-1", "user-1", "entry-1", {"id": "storno-1"})

  async def test_asset_component_replacement_both_asset_checks_before_release_after(self, leaves: dict[str, AsyncMock]) -> None:
    await hook("asset-component-replacement").before_reversal(_ctx())  # type: ignore[misc]
    leaves["assert_component_replacement_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")
    leaves["assert_value_adjustment_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")
    leaves["release_components_after_reversal"].assert_not_awaited()
    await hook("asset-component-replacement").after_reversal(_ctx())  # type: ignore[misc]
    leaves["release_components_after_reversal"].assert_awaited_once_with(SESSION, "company-1", "entry-1")

  async def test_supplier_invoice_registration_payments_check_before_pointer_release_after(self, leaves: dict[str, AsyncMock]) -> None:
    await hook("supplier-invoice-registration").before_reversal(_ctx())  # type: ignore[misc]
    leaves["assert_supplier_invoice_registration_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")
    leaves["release_supplier_invoice_registration_after_reversal"].assert_not_awaited()
    await hook("supplier-invoice-registration").after_reversal(_ctx())  # type: ignore[misc]
    leaves["release_supplier_invoice_registration_after_reversal"].assert_awaited_once_with(SESSION, "company-1", "entry-1")

  async def test_customer_invoice_verifikat_before_only(self, leaves: dict[str, AsyncMock]) -> None:
    assert hook("customer-invoice-verifikat").after_reversal is None
    await hook("customer-invoice-verifikat").before_reversal(_ctx())  # type: ignore[misc]
    leaves["assert_invoice_verifikat_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")

  async def test_salary_run_verifikat_before_only(self, leaves: dict[str, AsyncMock]) -> None:
    ctx = _ctx()
    assert hook("salary-run-verifikat").after_reversal is None
    await hook("salary-run-verifikat").before_reversal(ctx)  # type: ignore[misc]
    leaves["assert_salary_run_verifikat_reversible"].assert_awaited_once_with(SESSION, "company-1", ctx.entry)

  async def test_salary_run_verifikat_the_stornos_of_korrigera_lonekorning_pass_without_the_check(self, leaves: dict[str, AsyncMock]) -> None:
    await hook("salary-run-verifikat").before_reversal(_ctx(salary_run_correction=True))  # type: ignore[misc]
    leaves["assert_salary_run_verifikat_reversible"].assert_not_awaited()

  async def test_expense_claim_verifikat_before_only(self, leaves: dict[str, AsyncMock]) -> None:
    assert hook("expense-claim-verifikat").after_reversal is None
    await hook("expense-claim-verifikat").before_reversal(_ctx())  # type: ignore[misc]
    leaves["assert_expense_claim_verifikat_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")

  async def test_expense_claim_verifikat_the_storno_of_ta_bort_passes_without_the_check_and_only_that_one(self, leaves: dict[str, AsyncMock]) -> None:
    await hook("expense-claim-verifikat").before_reversal(_ctx(expense_claim_removal=True))  # type: ignore[misc]
    leaves["assert_expense_claim_verifikat_reversible"].assert_not_awaited()
    await hook("expense-claim-verifikat").before_reversal(_ctx(salary_run_correction=True))  # type: ignore[misc]
    leaves["assert_expense_claim_verifikat_reversible"].assert_awaited_once()

  async def test_passes_a_leaf_refusal_through_untouched(self, leaves: dict[str, AsyncMock]) -> None:
    refusal = RuntimeError("connection reset")
    leaves["assert_migrated_deduction_reversible"].side_effect = refusal
    with pytest.raises(RuntimeError) as caught:
      await hook("migrated-deduction").before_reversal(_ctx())  # type: ignore[misc]
    assert caught.value is refusal


CORRECTION = {"id": "entry-1", "source_type": "correction", "source_id": None, "lines": []}


def _ctx_for(source_type: str, source_id: str = "record-1") -> ReversalHookContext:
  return ReversalHookContext(
    session=SESSION,
    company_id="company-1",
    user_id="user-1",
    entry=CORRECTION,
    storno=STORNO,
    corrected_original={"id": "orig-1", "source_type": source_type, "source_id": source_id},
  )


class TestTheStornoOfACorrection:
  async def test_follows_a_correction_on_the_hooks_whose_record_the_rattelse_moves_and_on_the_salary_run(self) -> None:
    assert [h.id for h in REVERSAL_HOOKS if h.follows_correction] == [
      "invoice-payment-status",
      "supplier-invoice-registration",
      "customer-invoice-verifikat",
      "salary-run-verifikat",
      "expense-claim-verifikat",
    ]

  @pytest.mark.needs_stub("api.bookkeeping.reversal_hooks.select_correction_reversal_hooks")
  async def test_selects_by_the_corrected_verifikats_source_type_and_never_throws(self) -> None:
    for t in REVERSAL_MIRROR_REQUIRED:
      selected = select_correction_reversal_hooks(REVERSAL_HOOKS, t)
      assert all(h.follows_correction and t in h.source_types for h in selected), t
    assert [h.id for h in select_correction_reversal_hooks(REVERSAL_HOOKS, "salary_payment")] == ["salary-run-verifikat"]
    assert select_correction_reversal_hooks(REVERSAL_HOOKS, "rot_rut_reclaim") == []
    assert select_correction_reversal_hooks(REVERSAL_HOOKS, "storno") == []
    assert select_correction_reversal_hooks(REVERSAL_HOOKS, None) == []
    assert [h.id for h in select_correction_reversal_hooks(REVERSAL_HOOKS, "supplier_invoice_registered")] == ["supplier-invoice-registration"]

  async def test_invoice_payment_status_the_corrections_id_with_the_corrected_verifikats_source_columns(self, leaves: dict[str, AsyncMock]) -> None:
    await hook("invoice-payment-status").after_reversal(_ctx_for("invoice_paid", "invoice-1"))  # type: ignore[misc]
    leaves["sync_invoice_status_from_payment_entry"].assert_awaited_once_with(
      SESSION,
      "company-1",
      {"id": "entry-1", "source_type": "invoice_paid", "source_id": "invoice-1"},
      None,
      {"require_payment_row": True},
    )

  async def test_supplier_invoice_customer_invoice_and_expense_claim_hooks_by_the_corrections_own_id(self, leaves: dict[str, AsyncMock]) -> None:
    await hook("supplier-invoice-registration").before_reversal(_ctx_for("supplier_invoice_registered"))  # type: ignore[misc]
    await hook("supplier-invoice-registration").after_reversal(_ctx_for("supplier_invoice_registered"))  # type: ignore[misc]
    await hook("customer-invoice-verifikat").before_reversal(_ctx_for("invoice_created"))  # type: ignore[misc]
    await hook("expense-claim-verifikat").before_reversal(_ctx_for("expense_claim"))  # type: ignore[misc]
    leaves["assert_supplier_invoice_registration_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")
    leaves["release_supplier_invoice_registration_after_reversal"].assert_awaited_once_with(SESSION, "company-1", "entry-1")
    leaves["assert_invoice_verifikat_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")
    leaves["assert_expense_claim_verifikat_reversible"].assert_awaited_once_with(SESSION, "company-1", "entry-1")


class TestCycleGuard:
  async def test_sees_a_real_path_control_the_reclaim_service_reaches_the_engine(self) -> None:
    assert reaches("api.invoices.rot_rut_reclaim", lambda node: node == ENGINE) is not None

  @pytest.mark.parametrize("start", [*dict.fromkeys(HOOK_LEAVES.values()), COMPOSITION])
  async def test_never_reaches_the_engine_or_init(self, start: str) -> None:
    assert reaches(start, lambda node: node == ENGINE) is None, "path to the engine"
    assert reaches(start, lambda node: node == INIT) is None, "path to init"
