"""Port of src/lib/posting/__tests__/registries.test.ts (10 cases): the closed lists of the posting port (kinds,
categories, rule sources) and the POSTING_EVENTS switch."""

import pytest
from api.bookkeeping import posting_mode
from api.bookkeeping.mapping_version import MappingSource, mapping_version
from api.bookkeeping.posting_categories import (
  BUSINESS_EVENT_CATEGORIES,
  BUSINESS_EVENT_CATEGORY_PATTERN,
  category_for_template_group,
  category_for_transaction_category,
  is_business_event_category,
)
from api.bookkeeping.posting_kinds import (
  BUSINESS_EVENT_KIND_PATTERN,
  BUSINESS_EVENT_KINDS,
  KIND_BY_SOURCE_TYPE,
  KINDS_WITHOUT_SOURCE_TYPE,
  is_business_event_kind,
  kind_for_source_type,
)
from api.bookkeeping.posting_mode import posting_events_mode
from api.bookkeeping.template_groups import GROUP_ORDER
from api.settings import settings
from structlog.testing import capture_logs

# Every journal_entries.source_type the database accepts (journal_entries_source_type_check).
SOURCE_TYPES = """
  manual bank_transaction invoice_created invoice_paid invoice_cash_payment credit_note salary_payment opening_balance
  year_end storno correction import system tax_account inbox_item supplier_invoice_registered supplier_invoice_paid
  supplier_invoice_cash_payment supplier_credit_note currency_revaluation supplier_invoice_privately_paid reminder_fee
  accrual result_appropriation rot_rut_payout vat_settlement stripe_payout webshop_order expense_claim expense_payout
  rot_rut_reclaim pos_daily_sales rot_rut_reclassification collection_settlement customer_loss counterparty_setoff
""".split()

TRANSACTION_CATEGORIES = """
  income_services income_products income_other expense_equipment expense_software expense_travel expense_office
  expense_marketing expense_professional_services expense_education expense_representation expense_consumables
  expense_vehicle expense_telecom expense_bank_fees expense_card_fees expense_currency_exchange expense_other private
  uncategorized
""".split()


class TestBusinessEventKinds:
  def test_never_renames_or_drops_a_kind_append_new_ones_at_the_end(self) -> None:
    assert (
      list(BUSINESS_EVENT_KINDS)[:39]
      == """
      ledger.manual ledger.storno ledger.correction ledger.opening_balance ledger.history_import ledger.system
      ledger.accrual ledger.currency_revaluation bank.categorized sale.invoiced sale.payment_received sale.credited
      sale.reminder_fee sale.webshop_order sale.pos_daily_takings sale.payout_settled purchase.registered purchase.paid
      purchase.credited purchase.document_booked payroll.salary_paid expense.claimed expense.paid_out vat.settled
      year_end.closing year_end.result_appropriated se.rot_rut.payout_received se.rot_rut.reclaimed
      se.rot_rut.reclassified
      expense.mileage_allowance asset.depreciated asset.disposed se.tax_account.booked
      payroll.vacation_liability_adjusted sale.customer_loss counterparty.set_off asset.impaired
      asset.impairment_reversed ledger.k3_transition
      """.split()
    )

  def test_gives_every_source_type_the_database_accepts_a_kind_and_every_kind_but_the_producer_named_ones_a_source_type(self) -> None:
    for source_type in SOURCE_TYPES:
      assert kind_for_source_type(source_type) is not None, source_type
    assert sorted(KIND_BY_SOURCE_TYPE) == sorted(SOURCE_TYPES)
    reached = set(KIND_BY_SOURCE_TYPE.values())
    assert [kind for kind in BUSINESS_EVENT_KINDS if kind not in reached] == list(KINDS_WITHOUT_SOURCE_TYPE)
    assert reached.isdisjoint(KINDS_WITHOUT_SOURCE_TYPE)

  def test_keeps_kinds_unique_and_in_the_shape_the_database_checks(self) -> None:
    assert len(set(BUSINESS_EVENT_KINDS)) == len(BUSINESS_EVENT_KINDS)
    for kind in BUSINESS_EVENT_KINDS:
      assert BUSINESS_EVENT_KIND_PATTERN.match(kind), kind
      assert len(kind) <= 64
    assert is_business_event_kind("bank.categorized") is True
    assert is_business_event_kind("bank") is False
    for unknown in ("not_a_source_type", "toString", None):
      assert kind_for_source_type(unknown) is None


class TestBusinessEventCategories:
  def test_never_renames_or_drops_a_key_append_new_ones_at_the_end(self) -> None:
    assert (
      [c.key for c in BUSINESS_EVENT_CATEGORIES][:29]
      == """
      income.services income.products income.other income.sales expense.equipment expense.software expense.travel
      expense.office expense.marketing expense.professional_services expense.education expense.representation
      expense.consumables expense.vehicle expense.telecom expense.bank_fees expense.card_fees expense.currency_exchange
      expense.other expense.premises expense.goods expense.insurance expense.personnel finance.banking finance.other
      owner.transfer se.tax.settlement se.closing.appropriations
      expense.fees
      """.split()
    )

  def test_files_every_transaction_category_but_uncategorized_under_exactly_one_key(self) -> None:
    for category in TRANSACTION_CATEGORIES:
      if category == "uncategorized":
        continue
      [owner] = [c for c in BUSINESS_EVENT_CATEGORIES if category in c.transaction_categories]
      assert category_for_transaction_category(category) == owner.key
    assert category_for_transaction_category("uncategorized") is None
    assert category_for_transaction_category(None) is None

  def test_files_every_booking_template_family_under_exactly_one_key(self) -> None:
    for group in GROUP_ORDER:
      [owner] = [c for c in BUSINESS_EVENT_CATEGORIES if group in c.template_groups]
      assert category_for_template_group(group) == owner.key

  def test_keeps_keys_unique_in_the_database_shape_and_se_only_for_the_swedish_rule_sets(self) -> None:
    keys = [c.key for c in BUSINESS_EVENT_CATEGORIES]
    assert len(set(keys)) == len(keys)
    for key in keys:
      assert BUSINESS_EVENT_CATEGORY_PATTERN.match(key), key
      assert len(key) <= 64
    assert [key for key in keys if key.startswith("se.")] == ["se.tax.settlement", "se.closing.appropriations"]
    assert is_business_event_category("expense.software") is True
    assert is_business_event_category("expense_software") is False


class TestPostingEvents:
  def test_is_off_unless_set_to_shadow_or_strict(self) -> None:
    assert posting_events_mode({}) == "off"
    for value, mode in (("", "off"), ("off", "off"), ("shadow", "shadow"), (" Strict ", "strict"), ("on", "off"), ("true", "off")):
      assert posting_events_mode({"POSTING_EVENTS": value}) == mode, value

  def test_is_read_from_the_settings_at_every_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    assert posting_events_mode() == "off"
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    assert posting_events_mode() == "shadow"

  def test_warns_once_about_an_unknown_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(posting_mode, "_warned_unknown", None)
    with capture_logs() as logs:
      for value in ("on", "ON", "", "yes"):
        posting_events_mode({"POSTING_EVENTS": value})
    assert [(entry["log_level"], entry["value"]) for entry in logs] == [("warning", "on"), ("warning", "yes")]


RULE_SOURCES: dict[MappingSource, str] = {
  "bookingTemplate": "se.booking-template",
  "counterpartyTemplate": "counterparty-template",
  "mappingRule": "mapping-rule",
  "mappingEngine": "se.mapping-engine",
  "expenseClaim": "se.expense-claim",
  "mileageAllowance": "se.mileage-allowance",
  "posDailyTakings": "se.pos-daily-takings",
  "webshopOrder": "se.webshop-order-lines",
  "vatSettlement": "se.vat-settlement",
  "taxAccountRules": "se.skattekonto-rules",
  "taxAccountTransfer": "se.skattekonto-account-transfer",
  "assetDepreciation": "se.asset-depreciation",
  "assetDisposal": "se.asset-disposal",
  "salaryRun": "se.salary-run",
  "vacationYearClose": "se.vacation-year-close",
  "supplierInvoice": "se.supplier-invoice-lines",
  "customerInvoice": "se.customer-invoice-lines",
  "supplierPayment": "se.supplier-payment-lines",
  "yearEndClosing": "se.year-end-closing",
  "openingBalance": "se.opening-balance",
  "resultAppropriation": "se.result-appropriation",
  "kontantmetodCutoff": "se.kontantmetod-cutoff",
  "currencyRevaluation": "se.currency-revaluation",
  "yearEndDispositions": "se.year-end-dispositions",
  "accrualSchedule": "se.accrual-schedule",
  "yearEndAccruals": "se.year-end-accruals",
  "customerPayment": "se.customer-payment-lines",
  "rotRut": "se.rot-rut-lines",
  "reconciliationResidual": "se.reconciliation-residual",
  "vatRcBasisFix": "se.vat-rc-basis-fix",
  "collectionsSettlement": "se.collections-settlement-lines",
  "customerLoss": "se.customer-loss-lines",
}


class TestMappingVersion:
  def test_names_the_rule_source_and_the_rubric_version_else_the_build_else_unversioned(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert mapping_version("category", "bank-proposals.1+a38016f12abc") == "se.category-mapping@bank-proposals.1+a38016f12abc"
    for source, name in RULE_SOURCES.items():
      assert mapping_version(source, "r1") == f"{name}@r1"
    monkeypatch.setattr(settings, "RELEASE", "abcdef1234567890")
    assert mapping_version("category") == "se.category-mapping@abcdef123456"
    monkeypatch.setattr(settings, "RELEASE", "")
    assert mapping_version("category") == "se.category-mapping@unversioned"
