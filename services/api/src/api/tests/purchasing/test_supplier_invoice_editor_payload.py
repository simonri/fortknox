"""CreateSupplierInvoiceSchema takes what the supplier-invoice editor sends.

Accounted's form-payload.test.ts and limited-deduction.test.ts parse the editor's payload with the route's schema. The
editor is TypeScript and the schema Python, so the payloads below are what buildSupplierInvoicePayload
(apps/web/src/lib/supplier-invoices/form-payload.ts) gives for those cases, recorded from it.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema

PAYLOADS: dict[str, dict[str, Any]] = {
  'stated_moms': {
    'supplier_id': '550e8400-e29b-41d4-a716-446655440000',
    'supplier_invoice_number': 'F-1',
    'invoice_date': '2026-11-01',
    'due_date': '2026-11-30',
    'currency': 'SEK',
    'vat_treatment': 'standard_25',
    'reverse_charge': False,
    'paid_with_private_funds': False,
    'ore_rounding': False,
    'default_dimensions': {},
    'vat_breakdown': [{'vat_rate': 0.25, 'vat_amount': 3864.12}],
    'items': [
      {'description': 'Lokalhyra', 'amount': 17564.15, 'account_number': '5010', 'vat_rate': 0.25},
      {'description': 'Lokalhyra', 'amount': -2107.7, 'account_number': '5010', 'vat_rate': 0.25},
    ],
  },
  'limited_deduction': {
    'supplier_id': '550e8400-e29b-41d4-a716-446655440000',
    'supplier_invoice_number': 'F-1',
    'invoice_date': '2026-11-01',
    'due_date': '2026-11-30',
    'currency': 'SEK',
    'vat_treatment': 'standard_25',
    'reverse_charge': False,
    'paid_with_private_funds': False,
    'ore_rounding': False,
    'default_dimensions': {},
    'items': [{'description': 'Leasing', 'amount': 4500, 'account_number': '5615', 'vat_rate': 0.25, 'vat_amount': 500}],
  },
  'eu_goods': {
    'supplier_id': '550e8400-e29b-41d4-a716-446655440000',
    'supplier_invoice_number': 'F-1',
    'invoice_date': '2026-11-01',
    'due_date': '2026-11-30',
    'currency': 'EUR',
    'exchange_rate': 11.35,
    'vat_treatment': 'reverse_charge',
    'reverse_charge': True,
    'reverse_charge_kind': 'eu_goods',
    'paid_with_private_funds': False,
    'ore_rounding': False,
    'default_dimensions': {},
    'items': [{'description': 'Lokalhyra', 'amount': 1000, 'account_number': '4515', 'vat_rate': 0, 'reverse_charge_rate': 0.25}],
  },
  'self_billed': {
    'supplier_id': '550e8400-e29b-41d4-a716-446655440000',
    'is_self_billed': True,
    'invoice_date': '2026-11-01',
    'due_date': '2026-11-30',
    'currency': 'SEK',
    'vat_treatment': 'standard_25',
    'reverse_charge': False,
    'paid_with_private_funds': False,
    'ore_rounding': False,
    'default_dimensions': {},
    'items': [{'description': 'Lokalhyra', 'amount': 100, 'account_number': '5010', 'vat_rate': 0.25}],
  },
}


class TestEditorPayload:
  @pytest.mark.parametrize("name", list(PAYLOADS))
  def test_the_route_takes_the_payload(self, name: str) -> None:
    assert CreateSupplierInvoiceSchema.model_validate(PAYLOADS[name]).supplier_id

  def test_keeps_the_stated_moms_and_the_deductible_part(self) -> None:
    stated = CreateSupplierInvoiceSchema.model_validate(PAYLOADS["stated_moms"])
    assert [Decimal(str(entry.vat_amount)) for entry in stated.vat_breakdown or []] == [Decimal("3864.12")]
    limited = CreateSupplierInvoiceSchema.model_validate(PAYLOADS["limited_deduction"])
    assert [Decimal(str(item.vat_amount)) for item in limited.items] == [Decimal("500")]
