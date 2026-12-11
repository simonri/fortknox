"""Ports of src/lib/composition/__tests__/voucher-block-warnings.test.ts (7), payment-attest-gate.test.ts (6),
missing-underlag-errands.test.ts (4) and bank-line-suggestions.test.ts (5).

The leaves are replaced on their own modules, as the TS mocked them; most are PortStubs until their owners land, which
these wiring cases do not need. `module` is Accounted's lib/modules id (moduleForLibPath is not ported yet: the
expected id is spelled out). The cycle guards walk the api package's module-level imports (composition_helpers.reaches);
their control cases start from a module that does not read the plug-in yet (the voucher guard, the payment batch at its
old pin) and wait for it.
"""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.common.composition.bank_line_suggestions import BANK_LINE_SUGGESTIONS
from api.common.composition.missing_underlag_errands import MISSING_UNDERLAG_ERRANDS
from api.common.composition.payment_attest_gate import PAYMENT_ATTEST_GATE
from api.common.composition.voucher_block_warnings import VOUCHER_BLOCK_WARNINGS
from api.companies.modules_manifest import MODULE_IDS
from api.expenses.receipt_hunt import agent_worklist
from api.supplier_invoices import attest_policy_read
from api.tests.platform.composition_helpers import api_imports, is_frozen, reaches
from api.transactions import direct_booking, propose
from api.vat import voucher_filed_period_warning

pytestmark = pytest.mark.asyncio

SESSION: Any = object()
ENGINE = "api.bookkeeping.engine"
INIT = "api.common.init"


def _never_reaches(start: str, *targets: str, prefix: str | None = None) -> None:
  for target in targets:
    assert reaches(start, lambda node, t=target: node == t) is None, f"{start} reaches {target}"
  if prefix:
    assert reaches(start, lambda node: node.startswith(prefix)) is None, f"{start} reaches {prefix}"


class TestVoucherBlockWarnings:
  async def test_holds_the_vat_blocks_filed_period_warning_owned_by_the_module_of_its_leaf_and_is_frozen(self) -> None:
    assert [w.id for w in VOUCHER_BLOCK_WARNINGS] == ["vat-period-already-filed", "open-invoice-covers-posting", "reverse-charge-basis-twice"]
    vat = VOUCHER_BLOCK_WARNINGS[0]
    assert vat.module == "vat"
    assert vat.module in MODULE_IDS
    assert is_frozen(VOUCHER_BLOCK_WARNINGS)

  async def test_holds_the_invoicing_blocks_open_invoice_warning_owned_by_the_module_of_its_leaf(self) -> None:
    invoicing = VOUCHER_BLOCK_WARNINGS[1]
    assert invoicing.module == "invoicing"
    assert invoicing.module in MODULE_IDS
    assert is_frozen(invoicing)

  async def test_holds_the_vat_blocks_reverse_charge_basis_warning_owned_by_the_module_of_its_leaf(self) -> None:
    rc_basis = VOUCHER_BLOCK_WARNINGS[2]
    assert rc_basis.module == "vat"
    assert is_frozen(rc_basis)

  async def test_calls_filed_period_voucher_warning_once_with_the_same_arguments_and_returns_its_answer(self, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {"entry_date": "2026-09-27", "lines": [], "replaces": None}
    warning = {"code": "VAT_PERIOD_ALREADY_FILED", "message_sv": "sv", "message_en": "en", "details": {}}
    leaf = AsyncMock(return_value=warning)
    monkeypatch.setattr(voucher_filed_period_warning, "filed_period_voucher_warning", leaf)
    assert await VOUCHER_BLOCK_WARNINGS[0].warn(SESSION, "company-1", entry) is warning
    leaf.assert_awaited_once_with(SESSION, "company-1", entry)

  async def test_passes_a_failed_read_on_as_it_is(self, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = RuntimeError("filing record unreadable")
    monkeypatch.setattr(voucher_filed_period_warning, "filed_period_voucher_warning", AsyncMock(side_effect=failed))
    with pytest.raises(RuntimeError) as caught:
      await VOUCHER_BLOCK_WARNINGS[0].warn(SESSION, "company-1", {"entry_date": "2026-09-27", "lines": []})
    assert caught.value is failed

  @pytest.mark.needs_stub("api.bookkeeping.voucher_block_warnings.VoucherBlockWarning")
  async def test_cycle_guard_sees_a_real_path_control_the_guard_reaches_the_seam(self) -> None:
    assert reaches("api.bookkeeping.voucher_warnings_guard", lambda node: node == "api.common.composition.voucher_block_warnings") is not None

  @pytest.mark.parametrize(
    "start",
    [
      "api.vat.voucher_filed_period_warning",
      "api.invoices.voucher_open_invoice_warning",
      "api.vat.voucher_rc_basis_twice_warning",
      "api.common.composition.voucher_block_warnings",
    ],
  )
  async def test_cycle_guard_never_reaches_the_guard_engine_or_init(self, start: str) -> None:
    _never_reaches(start, "api.bookkeeping.voucher_warnings_guard", ENGINE, INIT)


class TestPaymentAttestGate:
  async def test_is_the_supplier_invoice_attest_policy_owned_by_the_module_of_its_leaf_and_frozen(self) -> None:
    assert PAYMENT_ATTEST_GATE.id == "supplier-invoice-attest-policy"
    assert PAYMENT_ATTEST_GATE.module == "supplier-invoices"
    assert PAYMENT_ATTEST_GATE.module in MODULE_IDS
    assert is_frozen(PAYMENT_ATTEST_GATE)

  async def test_calls_load_attest_blocked_invoice_ids_once_with_the_same_arguments(self, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = ["a", "b"]
    blocked = {"a"}
    leaf = AsyncMock(return_value=blocked)
    monkeypatch.setattr(attest_policy_read, "load_attest_blocked_invoice_ids", leaf)
    assert await PAYMENT_ATTEST_GATE.blocked_invoice_ids(SESSION, "company-1", ids) is blocked
    leaf.assert_awaited_once_with(SESSION, "company-1", ids)
    assert leaf.await_args is not None
    assert leaf.await_args.args[2] is ids

  async def test_answers_whether_the_company_attests_at_all_from_supplier_invoices_one_rule(self, monkeypatch: pytest.MonkeyPatch) -> None:
    attests = AsyncMock(side_effect=[False, True])
    blocked = AsyncMock()
    monkeypatch.setattr(attest_policy_read, "load_company_attests_supplier_invoices", attests)
    monkeypatch.setattr(attest_policy_read, "load_attest_blocked_invoice_ids", blocked)
    for expected in (False, True):
      assert await PAYMENT_ATTEST_GATE.attests_supplier_invoices(SESSION, "company-1") is expected
    assert attests.await_count == 2
    attests.assert_awaited_with(SESSION, "company-1")
    blocked.assert_not_awaited()

  async def test_passes_a_failed_read_on_as_it_is(self, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = RuntimeError("policy read failed")
    monkeypatch.setattr(attest_policy_read, "load_attest_blocked_invoice_ids", AsyncMock(side_effect=failed))
    with pytest.raises(RuntimeError) as caught:
      await PAYMENT_ATTEST_GATE.blocked_invoice_ids(SESSION, "company-1", ["a"])
    assert caught.value is failed

  @pytest.mark.needs_stub("api.transactions.payments.attest_gate.PaymentAttestGate")
  async def test_cycle_guard_sees_a_real_path_control_the_payment_file_reaches_the_gate(self) -> None:
    assert reaches("api.transactions.payments.batch_service", lambda node: node == "api.common.composition.payment_attest_gate") is not None

  @pytest.mark.parametrize("start", ["api.supplier_invoices.attest_policy_read", "api.common.composition.payment_attest_gate"])
  async def test_cycle_guard_never_reaches_payments_engine_or_init(self, start: str) -> None:
    # lib/payments is the payment block's code; its contract type is the one module of it the seam imports (the TS
    # imported it as a type), so the walk starts below it.
    _never_reaches(start, ENGINE, INIT)
    for nxt in api_imports(start) - {"api.transactions.payments.attest_gate"}:
      assert reaches(nxt, lambda node: node.startswith("api.transactions.payments.")) is None, nxt


class TestMissingUnderlagErrands:
  async def test_is_frozen_owned_by_the_module_of_its_leaf_and_imports_only_that_leaf(self) -> None:
    assert is_frozen(MISSING_UNDERLAG_ERRANDS)
    assert MISSING_UNDERLAG_ERRANDS.module == "inbox"
    imported = api_imports("api.common.composition.missing_underlag_errands") - {"api.reports.missing_underlag_errands"}
    assert imported == {"api.expenses.receipt_hunt.agent_worklist"}

  async def test_caps_the_rows_to_classify_at_the_receipt_hunts_own_window(self) -> None:
    assert MISSING_UNDERLAG_ERRANDS.max_rows == 500
    assert agent_worklist.VERIFIKAT_WINDOW == 500

  async def test_kinds_with_the_same_arguments_its_result_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
    kinds = {"je-1": "no_purchase"}
    leaf = AsyncMock(return_value=kinds)
    monkeypatch.setattr(agent_worklist, "verifikat_next_step_kinds", leaf)
    rows = [{"journal_entry_id": "je-1", "description": "Överföring", "source_type": "bank_transaction"}]
    assert await MISSING_UNDERLAG_ERRANDS.kinds(SESSION, "company-1", rows) is kinds
    leaf.assert_awaited_once_with(SESSION, "company-1", rows)

  async def test_kinds_passes_a_failure_through_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
    failure = RuntimeError("transactions lookup failed: timeout")
    monkeypatch.setattr(agent_worklist, "verifikat_next_step_kinds", AsyncMock(side_effect=failure))
    with pytest.raises(RuntimeError) as caught:
      await MISSING_UNDERLAG_ERRANDS.kinds(SESSION, "company-1", [])
    assert caught.value is failure


class TestBankLineSuggestions:
  async def test_is_frozen_owned_by_the_module_of_its_leaves_and_imports_only_those_leaves(self) -> None:
    assert is_frozen(BANK_LINE_SUGGESTIONS)
    assert BANK_LINE_SUGGESTIONS.module == "transactions"
    imported = api_imports("api.common.composition.bank_line_suggestions") - {"api.agent.suggestion_log.bank_line_suggestions"}
    assert imported == {"api.transactions.direct_booking", "api.transactions.propose"}
    # The value the policy version reads (direct-booking.ts at f55bc8614).
    assert BANK_LINE_SUGGESTIONS.policy_version() == "direct-booking.6;assistant_sure=0.8;counterpart_seen=3;calibrator=none"

  @pytest.mark.needs_stub("api.transactions.propose.bank_proposal_rules_revision")
  async def test_rules_revision_and_policy_version_the_constants_the_log_recorded_before(self) -> None:
    assert BANK_LINE_SUGGESTIONS.rules_revision("company-1") == "bank-proposals.7"
    assert BANK_LINE_SUGGESTIONS.policy_version() == direct_booking.DIRECT_BOOKING_POLICY_VERSION

  @pytest.mark.needs_stub("api.transactions.propose.bank_proposal_rules_revision")
  async def test_rules_revision_a_company_proposed_for_by_the_precedent_rules_records_them(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.settings import settings

    monkeypatch.setattr(settings, "BOOKING_PRECEDENT_COMPANY_IDS", "company-1", raising=False)
    assert BANK_LINE_SUGGESTIONS.rules_revision("company-1") == "bank-proposals.7+precedent.1"
    assert BANK_LINE_SUGGESTIONS.rules_revision("company-2") == "bank-proposals.7"

  async def test_propose_its_result_and_failure_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
    offers = {"proposals": {}, "assistant_reads": {}}
    leaf = AsyncMock(return_value=offers)
    monkeypatch.setattr(propose, "propose_for_transactions", leaf)
    transactions = [{"id": "tx-1"}]
    assert await BANK_LINE_SUGGESTIONS.propose(SESSION, "company-1", transactions) is offers
    leaf.assert_awaited_once_with(SESSION, "company-1", transactions)

    failure = RuntimeError("rules read failed")
    leaf.side_effect = failure
    with pytest.raises(RuntimeError) as caught:
      await BANK_LINE_SUGGESTIONS.propose(SESSION, "company-1", transactions)
    assert caught.value is failure

  @pytest.mark.needs_stub("api.transactions.direct_booking.confidence_band")
  async def test_confidence_band_the_direct_booking_policy_band_of_the_offer(self) -> None:
    offer = {
      "id": "rule:r1",
      "source": "rule",
      "account": "5410",
      "label": "Förbrukningsinventarier",
      "category": "expense_equipment",
      "vat_treatment": "standard_25",
      "amount": -500,
      "confidence": 0.92,
    }
    for proposal in (offer, {**offer, "rule_own": True}, {**offer, "rule_own": True, "rule_requires_review": True}):
      for booking in ({"enabled": True}, {"enabled": False}):
        assert BANK_LINE_SUGGESTIONS.confidence_band(proposal, booking) == direct_booking.confidence_band(proposal, booking)
    assert BANK_LINE_SUGGESTIONS.confidence_band({**offer, "rule_own": True}, {"enabled": True}) == "direct"
    assert BANK_LINE_SUGGESTIONS.confidence_band({**offer, "rule_own": True}, {"enabled": False}) == "review"
