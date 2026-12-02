"""Port of src/lib/api/__tests__/schemas.test.ts, part 1: enum schemas and invoice schemas."""

import pytest
from api.common.api_schemas.enums import (
  AccountingMethodSchema,
  AccountTypeSchema,
  CurrencySchema,
  CustomerTypeSchema,
  DeadlinePrioritySchema,
  DeadlineTypeSchema,
  DocumentUploadSourceSchema,
  EntityTypeSchema,
  InvoiceDocumentTypeSchema,
  JournalEntrySourceTypeSchema,
  MappingRuleTypeSchema,
  MomsPeriodSchema,
  NormalBalanceSchema,
  RiskLevelSchema,
  SupplierTypeSchema,
  TaxDeadlineTypeSchema,
  TransactionCategorySchema,
  VatTreatmentSchema,
)
from api.common.api_schemas.invoices import (
  CreateCreditNoteSchema,
  CreateInvoiceItemSchema,
  CreateInvoiceSchema,
  InvoiceEmailPreviewSchema,
  InvoicePreviewSchema,
  MarkInvoicePaidSchema,
  SendInvoiceSchema,
  UpdateInvoiceSchema,
)
from api.common.api_schemas.settings import UpdateSettingsSchema
from api.tests.platform.api_schemas_helpers import SCHEMAS_AT_PIN, VALID_UUID, data, find, invoice, invoice_item, issues, ok, paths

DEDUCTION_STUB = "api.invoices.service.deduction_line_issues"
COUNTRY_STUB = "api.vat.service.normalize_country_code"


class TestEnumSchemas:
  def test_entity_type_schema_accepts_valid_values(self) -> None:
    assert ok(EntityTypeSchema, "enskild_firma")
    assert ok(EntityTypeSchema, "aktiebolag")

  def test_entity_type_schema_rejects_invalid_values(self) -> None:
    assert not ok(EntityTypeSchema, "llc")
    assert not ok(EntityTypeSchema, "")
    assert not ok(EntityTypeSchema, 123)

  def test_customer_type_schema_accepts_all_4_types(self) -> None:
    for val in ["individual", "swedish_business", "eu_business", "non_eu_business"]:
      assert ok(CustomerTypeSchema, val)

  def test_supplier_type_schema_accepts_3_types(self) -> None:
    for val in ["swedish_business", "eu_business", "non_eu_business"]:
      assert ok(SupplierTypeSchema, val)
    # individual is not a valid supplier type
    assert not ok(SupplierTypeSchema, "individual")

  def test_vat_treatment_schema_accepts_all_6_treatments(self) -> None:
    for val in ["standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt"]:
      assert ok(VatTreatmentSchema, val)

  @SCHEMAS_AT_PIN
  def test_currency_schema_accepts_supported_currencies(self) -> None:
    for c in ["SEK", "EUR", "USD", "GBP", "NOK", "DKK", "CHF", "CAD"]:
      assert ok(CurrencySchema, c)
    assert not ok(CurrencySchema, "JPY")

  def test_transaction_category_schema_accepts_all_16_categories(self) -> None:
    categories = [
      "income_services",
      "income_products",
      "income_other",
      "expense_equipment",
      "expense_software",
      "expense_travel",
      "expense_office",
      "expense_marketing",
      "expense_professional_services",
      "expense_education",
      "expense_bank_fees",
      "expense_card_fees",
      "expense_currency_exchange",
      "expense_other",
      "private",
      "uncategorized",
    ]
    for c in categories:
      assert ok(TransactionCategorySchema, c)
    assert not ok(TransactionCategorySchema, "unknown")

  def test_journal_entry_source_type_schema_accepts_all_source_types(self) -> None:
    sources = [
      "manual",
      "bank_transaction",
      "invoice_created",
      "invoice_paid",
      "invoice_cash_payment",
      "credit_note",
      "salary_payment",
      "opening_balance",
      "year_end",
      "storno",
      "correction",
      "import",
      "system",
      "supplier_invoice_registered",
      "supplier_invoice_paid",
      "supplier_invoice_cash_payment",
      "supplier_credit_note",
      "vat_settlement",
    ]
    for s in sources:
      assert ok(JournalEntrySourceTypeSchema, s)

  def test_account_type_schema_covers_all_account_classes(self) -> None:
    for t in ["asset", "equity", "liability", "revenue", "expense"]:
      assert ok(AccountTypeSchema, t)

  def test_risk_level_schema_accepts_all_risk_levels(self) -> None:
    for r in ["NONE", "LOW", "MEDIUM", "HIGH", "VERY_HIGH"]:
      assert ok(RiskLevelSchema, r)

  def test_invoice_document_type_schema_accepts_all_document_types(self) -> None:
    for t in ["invoice", "proforma", "delivery_note"]:
      assert ok(InvoiceDocumentTypeSchema, t)

  def test_accounting_method_schema_accepts_accrual_and_cash(self) -> None:
    assert ok(AccountingMethodSchema, "accrual")
    assert ok(AccountingMethodSchema, "cash")
    assert not ok(AccountingMethodSchema, "hybrid")

  def test_moms_period_schema_accepts_reporting_periods(self) -> None:
    for p in ["monthly", "quarterly", "yearly"]:
      assert ok(MomsPeriodSchema, p)

  def test_deadline_type_schema_and_deadline_priority_schema(self) -> None:
    for t in ["delivery", "invoicing", "report", "tax", "other"]:
      assert ok(DeadlineTypeSchema, t)
    for p in ["critical", "important", "normal"]:
      assert ok(DeadlinePrioritySchema, p)

  def test_tax_deadline_type_schema_accepts_all_swedish_tax_deadlines(self) -> None:
    types = [
      "moms_monthly",
      "moms_quarterly",
      "moms_yearly",
      "f_skatt",
      "arbetsgivardeklaration",
      "inkomstdeklaration_ef",
      "inkomstdeklaration_ab",
      "arsredovisning",
      "arsstamma",
      "periodisk_sammanstallning",
    ]
    for t in types:
      assert ok(TaxDeadlineTypeSchema, t)
    # Retired: replaced by the statutory arsstamma deadline (ABL 7:10).
    assert not ok(TaxDeadlineTypeSchema, "bokslut")

  def test_normal_balance_schema_and_mapping_rule_type_schema(self) -> None:
    for b in ["debit", "credit"]:
      assert ok(NormalBalanceSchema, b)
    for t in ["mcc_code", "merchant_name", "description_pattern", "amount_threshold", "combined"]:
      assert ok(MappingRuleTypeSchema, t)

  def test_document_upload_source_schema_accepts_all_sources(self) -> None:
    for s in ["camera", "file_upload", "email", "e_invoice", "scan", "api", "system"]:
      assert ok(DocumentUploadSourceSchema, s)


class TestCreateInvoiceRotRutLineCompleteness:
  @staticmethod
  def rut_line(**extra: object) -> dict[str, object]:
    return invoice_item(deduction_type="rut", **extra)

  def test_requires_a_same_kind_arbetstyp_and_hours_on_invoice_documents(self) -> None:
    got = paths(CreateInvoiceSchema, invoice(items=[self.rut_line()]))
    assert "items.0.work_type" in got
    assert "items.0.labor_hours" in got
    assert paths(CreateInvoiceSchema, invoice(items=[self.rut_line(work_type="BYGG", labor_hours=2)])) == ["items.0.work_type"]
    assert ok(CreateInvoiceSchema, invoice(items=[self.rut_line(work_type="STAD", labor_hours=2)]))
    # Schablontjänst: no hours needed
    assert ok(CreateInvoiceSchema, invoice(items=[self.rut_line(work_type="TVATT")]))

  def test_does_not_apply_to_proformas_delivery_notes_nor_to_text_rows(self) -> None:
    assert ok(CreateInvoiceSchema, invoice(document_type="proforma", items=[self.rut_line()]))
    assert ok(CreateInvoiceSchema, invoice(items=[invoice_item(line_type="text", description="", deduction_type="rut")]))

  def test_applies_to_update_invoice_schema_too(self) -> None:
    body = invoice(items=[self.rut_line()])
    assert not ok(UpdateInvoiceSchema, body)
    assert ok(UpdateInvoiceSchema, {**body, "items": [self.rut_line(work_type="STAD", labor_hours=1)]})


class TestInvoiceQrMode:
  def test_lets_an_invoice_choose_its_qr_code_or_inherit_the_company_default_with_null(self) -> None:
    for qr_mode in ["auto", "bank_app", "swish", "payment_link", "none", None]:
      created = data(CreateInvoiceSchema, invoice(qr_mode=qr_mode))
      assert created["qr_mode"] == qr_mode
      assert ok(UpdateInvoiceSchema, invoice(qr_mode=qr_mode))
    # Omitted stays omitted: a draft edit without it keeps the stored choice.
    assert "qr_mode" not in data(CreateInvoiceSchema, invoice())

  def test_refuses_a_value_that_is_not_a_mode(self) -> None:
    assert not ok(CreateInvoiceSchema, invoice(qr_mode="all"))
    assert not ok(UpdateInvoiceSchema, invoice(qr_mode=""))

  def test_lets_the_company_settings_choose_the_default_and_keeps_accepting_the_superseded_switch(self) -> None:
    assert ok(UpdateSettingsSchema, {"invoice_qr_mode": "payment_link"})
    assert not ok(UpdateSettingsSchema, {"invoice_qr_mode": None})
    assert not ok(UpdateSettingsSchema, {"invoice_qr_mode": "qr"})
    assert ok(UpdateSettingsSchema, {"invoice_show_payment_qr": True})


class TestInvoicePreviewSchema:
  def test_accepts_a_draft_with_no_customer_no_rows_and_empty_dates_yet(self) -> None:
    parsed = data(InvoicePreviewSchema, {"customer_id": "", "invoice_date": "", "qr_mode": "", "payment_cash_account_id": ""})
    assert {k: parsed[k] for k in ("customer_id", "invoice_date", "qr_mode", "payment_cash_account_id", "items")} == {
      "customer_id": None,
      "invoice_date": None,
      "qr_mode": None,
      "payment_cash_account_id": None,
      "items": [],
    }

  def test_accepts_a_row_being_typed_empty_description_cleared_number_fields(self) -> None:
    parsed = data(InvoicePreviewSchema, {"items": [{"description": "", "quantity": None, "unit": None, "unit_price": None, "vat_rate": None}]})
    item = parsed["items"][0]
    assert {k: item[k] for k in ("description", "quantity", "unit", "unit_price")} == {"description": "", "quantity": 0, "unit": "", "unit_price": 0}

  @pytest.mark.needs_stub(COUNTRY_STUB)
  def test_takes_every_field_the_write_path_uses(self) -> None:
    parsed = data(
      InvoicePreviewSchema,
      {
        "delivery_date": "2026-07-01",
        "ore_rounding": False,
        "vat_treatment": "export",
        "delivery_country": "no",
        "deduction_apartment_number": "1102",
        "deduction_brf_org_number": "769600-1234",
        "qr_mode": "swish",
        "payment_cash_account_id": "6f1c2a3e-0000-4000-8000-000000000003",
        "credited_invoice_id": "6f1c2a3e-0000-4000-8000-000000000002",
      },
    )
    assert parsed["delivery_country"] == "NO"
    assert parsed["vat_treatment"] == "export"
    assert parsed["ore_rounding"] is False

  @pytest.mark.parametrize(
    ("label", "raw"),
    [
      ("a string quantity", {"items": [{"description": "x", "quantity": "1", "unit": "st", "unit_price": 1}]}),
      ("an impossible date", {"invoice_date": "2026-02-30"}),
      ("an unknown QR mode", {"qr_mode": "all"}),
      ("a customer id that is not a uuid", {"customer_id": "customer-1"}),
      pytest.param("a delivery country that is no country", {"delivery_country": "XX"}, marks=pytest.mark.needs_stub(COUNTRY_STUB)),
    ],
  )
  def test_refuses(self, label: str, raw: dict[str, object]) -> None:
    assert not ok(InvoicePreviewSchema, raw)


class TestPerSendEmailTexts:
  def test_lets_a_send_replace_the_subject_and_the_message_within_limits(self) -> None:
    assert ok(SendInvoiceSchema, {"email_subject": "Faktura {fakturanummer}", "email_body": "Hej!"})
    assert ok(SendInvoiceSchema, {"email_subject": None, "email_body": None})
    assert ok(SendInvoiceSchema, {"email_subject": "x" * 200})
    assert not ok(SendInvoiceSchema, {"email_subject": "x" * 201})
    assert ok(SendInvoiceSchema, {"email_body": "x" * 5000})
    assert not ok(SendInvoiceSchema, {"email_body": "x" * 5001})

  def test_previews_the_same_texts_with_the_draft(self) -> None:
    assert ok(InvoiceEmailPreviewSchema, {"email_subject": "Hej", "items": []})
    assert not ok(InvoiceEmailPreviewSchema, {"email_subject": "x" * 201})


class TestCreateInvoiceSchemaAccepts:
  """The CreateInvoiceSchema cases that reach refineRotRutLineCompleteness (deductionLineIssues)."""

  def test_accepts_a_valid_invoice(self) -> None:
    assert ok(CreateInvoiceSchema, invoice())

  def test_payment_link_url_accepts_a_valid_https_url(self) -> None:
    assert data(CreateInvoiceSchema, invoice(payment_link_url="https://buy.stripe.com/test_abc123"))["payment_link_url"] == "https://buy.stripe.com/test_abc123"

  def test_payment_link_url_normalises_empty_string_to_undefined(self) -> None:
    assert "payment_link_url" not in data(CreateInvoiceSchema, invoice(payment_link_url=""))

  def test_accepts_invoice_with_per_line_vat_rates(self) -> None:
    items = [invoice_item(vat_rate=0.25), invoice_item(description="Food", vat_rate=0.12), invoice_item(description="Books", vat_rate=0.06)]
    assert ok(CreateInvoiceSchema, invoice(items=items))

  def test_accepts_vat_rate_of_25(self) -> None:
    assert ok(CreateInvoiceSchema, invoice(items=[invoice_item(vat_rate=25)]))

  def test_accepts_vat_rate_of_0(self) -> None:
    assert ok(CreateInvoiceSchema, invoice(items=[invoice_item(vat_rate=0)]))

  def test_allows_negative_unit_price(self) -> None:
    assert ok(CreateInvoiceSchema, invoice(items=[invoice_item(unit_price=-100)]))

  def test_treats_empty_self_billing_strings_as_omitted(self) -> None:
    # The dashboard form always sends the self-billing fields ('' for a normal invoice).
    parsed = data(CreateInvoiceSchema, invoice(external_invoice_number="", self_billing_agreement_ref="", received_date=""))
    assert "external_invoice_number" not in parsed
    assert "self_billing_agreement_ref" not in parsed
    assert "received_date" not in parsed

  def test_still_accepts_real_self_billing_values(self) -> None:
    parsed = data(
      CreateInvoiceSchema,
      invoice(is_self_billed=True, external_invoice_number="CUST-2026-014", self_billing_agreement_ref="AVTAL-7", received_date="2026-07-07"),
    )
    assert parsed["external_invoice_number"] == "CUST-2026-014"
    assert parsed["received_date"] == "2026-07-07"


class TestCreateInvoiceSchemaFieldRules:
  """The CreateInvoiceSchema cases decided before the line-completeness refinement (or a proforma, which skips it)."""

  def test_accepts_invoice_with_optional_fields(self) -> None:
    assert ok(CreateInvoiceSchema, invoice(document_type="proforma", your_reference="John Doe", our_reference="Jane Doe", notes="Net 30"))

  def test_payment_link_url_rejects_non_https_and_malformed_values(self) -> None:
    bad = ["http://buy.stripe.com/abc", "javascript:alert(1)", "not a url", f"https://pay.example.se/{'a' * 2049}"]
    for value in bad:
      assert not ok(CreateInvoiceSchema, invoice(payment_link_url=value))

  def test_rejects_missing_customer_id(self) -> None:
    rest = invoice()
    del rest["customer_id"]
    assert not ok(CreateInvoiceSchema, rest)

  def test_rejects_invalid_customer_id(self) -> None:
    assert not ok(CreateInvoiceSchema, invoice(customer_id="not-a-uuid"))

  def test_rejects_invalid_date_format(self) -> None:
    assert not ok(CreateInvoiceSchema, invoice(invoice_date="15/03/2025"))

  def test_rejects_invalid_currency(self) -> None:
    assert not ok(CreateInvoiceSchema, invoice(currency="JPY"))

  def test_rejects_empty_items_array(self) -> None:
    items_error = find(issues(CreateInvoiceSchema, invoice(items=[])), path_has="items")
    assert items_error is not None
    assert "At least one item" in items_error.message

  def test_rejects_item_with_empty_description(self) -> None:
    assert not ok(CreateInvoiceSchema, invoice(items=[invoice_item(description="")]))

  # #3553: a 0 x 0 information row and a deduction as a negative quantity ride beside a billable row.
  @SCHEMAS_AT_PIN
  def test_accepts_an_item_with_zero_quantity_beside_a_billable_one(self) -> None:
    assert ok(CreateInvoiceSchema, invoice(items=[invoice_item(), invoice_item(quantity=0, unit_price=0)]))

  @SCHEMAS_AT_PIN
  def test_accepts_an_item_with_negative_quantity_beside_a_billable_one(self) -> None:
    assert ok(CreateInvoiceSchema, invoice(items=[invoice_item(quantity=10), invoice_item(quantity=-5)]))

  def test_rejects_vat_rate_over_100(self) -> None:
    assert not ok(CreateInvoiceSchema, invoice(items=[invoice_item(vat_rate=101)]))

  def test_rejects_invalid_document_type(self) -> None:
    assert not ok(CreateInvoiceSchema, invoice(document_type="receipt"))


class TestUpdateInvoiceSchema:
  def test_accepts_a_valid_update_body(self) -> None:
    assert ok(UpdateInvoiceSchema, invoice())

  def test_rejects_an_empty_items_array(self) -> None:
    assert not ok(UpdateInvoiceSchema, invoice(items=[]))

  def test_rejects_an_invalid_item_shape(self) -> None:
    assert not ok(UpdateInvoiceSchema, invoice(items=[invoice_item(description="")]))

  def test_drops_save_as_draft(self) -> None:
    # Editing a draft never re-creates it.
    assert "save_as_draft" not in data(UpdateInvoiceSchema, invoice(save_as_draft=True))


class TestCreateInvoiceItemSchema:
  def test_accepts_valid_item_with_all_fields(self) -> None:
    assert ok(CreateInvoiceItemSchema, invoice_item(vat_rate=0.25))

  def test_accepts_item_without_vat_rate(self) -> None:
    assert ok(CreateInvoiceItemSchema, invoice_item())

  def test_rejects_non_numeric_quantity(self) -> None:
    assert not ok(CreateInvoiceItemSchema, invoice_item(quantity="ten"))

  def test_accepts_orgnr_shaped_brf_org_number_values(self) -> None:
    for value in ["769600-0000", "7696000000", "167696000000"]:
      assert ok(CreateInvoiceItemSchema, invoice_item(brf_org_number=value))

  def test_normalizes_an_empty_brf_org_number_to_null(self) -> None:
    assert data(CreateInvoiceItemSchema, invoice_item(brf_org_number=""))["brf_org_number"] is None

  def test_rejects_malformed_brf_org_number_values(self) -> None:
    # incl. a 12-digit value without the mandatory sekelsiffra 16 prefix
    for value in ["---", "123", "76-96000000", "ABC600-0000", "123456789012"]:
      assert not ok(CreateInvoiceItemSchema, invoice_item(brf_org_number=value))

  def test_rejects_a_product_row_with_an_empty_description(self) -> None:
    assert not ok(CreateInvoiceItemSchema, invoice_item(description="   "))

  # #3553: a 0 x 0 information row (Peppol carries no text rows) and a deduction as a negative quantity at a
  # positive price.
  @SCHEMAS_AT_PIN
  def test_accepts_a_product_row_with_zero_quantity_and_price(self) -> None:
    assert ok(CreateInvoiceItemSchema, invoice_item(quantity=0, unit_price=0))

  @SCHEMAS_AT_PIN
  def test_accepts_a_product_row_with_a_negative_quantity(self) -> None:
    assert ok(CreateInvoiceItemSchema, invoice_item(quantity=-2, unit_price=1000))

  def test_rejects_a_negative_quantity_on_a_sales_order_line(self) -> None:
    assert not ok(CreateInvoiceItemSchema, invoice_item(quantity=-1, sales_order_item_id="00000000-0000-4000-8000-000000000001"))

  def test_rejects_a_negative_quantity_on_a_rot_row_the_claim_sums_positive_rows_only(self) -> None:
    raw = invoice_item(quantity=-2, unit_price=500, deduction_type="rot", work_type="bygg", labor_hours=2)
    assert "quantity" in paths(CreateInvoiceItemSchema, raw)

  def test_rejects_a_product_row_whose_quantity_is_not_a_number(self) -> None:
    assert not ok(CreateInvoiceItemSchema, invoice_item(quantity=float("nan")))

  def test_accepts_a_free_text_row_with_an_empty_description_and_zero_amounts(self) -> None:
    assert ok(CreateInvoiceItemSchema, {"line_type": "text", "description": "", "quantity": 0, "unit": "", "unit_price": 0})

  def test_accepts_a_free_text_row_carrying_explanatory_text(self) -> None:
    raw = {"line_type": "text", "description": "Arbetet utfört enligt offert 2026-04", "quantity": 0, "unit": "", "unit_price": 0}
    assert ok(CreateInvoiceItemSchema, raw)


class TestCreateCreditNoteSchema:
  def test_accepts_valid_credit_note_reference(self) -> None:
    assert ok(CreateCreditNoteSchema, {"credited_invoice_id": VALID_UUID})

  def test_accepts_credit_note_with_reason(self) -> None:
    assert ok(CreateCreditNoteSchema, {"credited_invoice_id": VALID_UUID, "reason": "Duplicate billing"})

  def test_rejects_missing_credited_invoice_id(self) -> None:
    assert not ok(CreateCreditNoteSchema, {})

  def test_rejects_non_uuid_credited_invoice_id(self) -> None:
    assert not ok(CreateCreditNoteSchema, {"credited_invoice_id": "INV-001"})


class TestMarkInvoicePaidSchema:
  def test_accepts_empty_object(self) -> None:
    assert ok(MarkInvoicePaidSchema, {})

  def test_accepts_payment_date(self) -> None:
    assert ok(MarkInvoicePaidSchema, {"payment_date": "2024-07-15"})

  def test_accepts_exchange_rate_difference_positive_gain(self) -> None:
    assert ok(MarkInvoicePaidSchema, {"exchange_rate_difference": 200})

  def test_accepts_exchange_rate_difference_negative_loss(self) -> None:
    assert ok(MarkInvoicePaidSchema, {"exchange_rate_difference": -300})

  def test_accepts_all_fields_together(self) -> None:
    assert ok(MarkInvoicePaidSchema, {"payment_date": "2024-07-15", "exchange_rate_difference": 150.50, "notes": "Paid via Wise"})

  # crm#1823: the account the payment landed on.
  @SCHEMAS_AT_PIN
  def test_accepts_a_19xx_payment_account(self) -> None:
    assert data(MarkInvoicePaidSchema, {"payment_account": "1931"})["payment_account"] == "1931"

  @SCHEMAS_AT_PIN
  def test_rejects_a_payment_account_outside_19xx_or_sent_as_a_number(self) -> None:
    assert not ok(MarkInvoicePaidSchema, {"payment_account": "1686"})
    assert not ok(MarkInvoicePaidSchema, {"payment_account": "2440"})
    assert not ok(MarkInvoicePaidSchema, {"payment_account": 1931})

  @SCHEMAS_AT_PIN
  def test_rejects_payment_account_together_with_custom_lines(self) -> None:
    raw = {
      "payment_account": "1931",
      "lines": [
        {"account_number": "1930", "debit_amount": 100, "credit_amount": 0},
        {"account_number": "1510", "debit_amount": 0, "credit_amount": 100},
      ],
    }
    assert issues(MarkInvoicePaidSchema, raw)[0].path == ["payment_account"]

  def test_rejects_invalid_payment_date_format(self) -> None:
    assert not ok(MarkInvoicePaidSchema, {"payment_date": "15/07/2024"})

  def test_rejects_non_number_exchange_rate_difference(self) -> None:
    assert not ok(MarkInvoicePaidSchema, {"exchange_rate_difference": "big gain"})
