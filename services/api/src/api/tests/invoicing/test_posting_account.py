"""Port of src/lib/invoices/__tests__/posting-account.test.ts (5, invoicing.delta.10): what an invoice line may post to
(PH 246)."""

import re

import pytest
from api.common.api_schemas.invoices import CreateInvoiceItemSchema
from api.invoices.build_invoice_write import is_zero_vat_only_posting_account
from api.invoices.service import INVOICE_POSTING_ACCOUNT_REGEX, is_invoice_line_posting_account
from pydantic import ValidationError


@pytest.mark.parametrize("account", ["1385", "1510", "2420", "3001", "3041", "8251", "8262", "8313", "8361"])
def test_takes_class_1_to_3_and_the_interest_income_groups(account: str) -> None:
  assert is_invoice_line_posting_account(account) is True


@pytest.mark.parametrize("account", ["4010", "5010", "6570", "7010", "8010", "8210", "8220", "8336", "8410", "8811", "8910", "825", "82510"])
def test_keeps_costs_payroll_and_the_rest_of_class_8_out(account: str) -> None:
  assert is_invoice_line_posting_account(account) is False


def test_leaves_the_article_account_rule_at_class_1_to_3() -> None:
  assert re.search(INVOICE_POSTING_ACCOUNT_REGEX, "8251") is None
  assert re.search(INVOICE_POSTING_ACCOUNT_REGEX, "3041") is not None


def test_requires_0_percent_vat_on_balance_sheet_and_interest_lines_only() -> None:
  assert is_zero_vat_only_posting_account("1385") is True
  assert is_zero_vat_only_posting_account("8251") is True
  assert is_zero_vat_only_posting_account("3001") is False


def test_the_invoice_item_schema_accepts_an_interest_row_and_refuses_a_cost_account() -> None:
  base = {"description": "Ränta oktober", "quantity": 1, "unit": "st", "unit_price": 500, "vat_rate": 0}
  assert CreateInvoiceItemSchema.model_validate({**base, "revenue_account": "8251"}).revenue_account == "8251"
  with pytest.raises(ValidationError):
    CreateInvoiceItemSchema.model_validate({**base, "revenue_account": "8410"})
