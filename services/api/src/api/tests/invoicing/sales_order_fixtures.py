"""src/lib/sales-orders/__tests__/fixtures.ts: the synthetic kundorder fixtures the sales-order lib tests share.

The pure tests use the in-memory shapes below (makeSalesOrder, makeSalesOrderItem, makeOrderCustomer). The service
tests insert the same order, lines and customer through the row helpers of test_sales_order_routes.py, which carry the
same defaults; `invoicedRow(item, qty)` there is a live invoice line linked to the order line.
"""

from typing import Any

IDS = {
  "company": "company-1",
  "user": "user-1",
  "order": "a1000000-0000-4000-8000-000000000001",
  "customer": "c1000000-0000-4000-8000-000000000001",
  "other_customer": "c1000000-0000-4000-8000-000000000002",
  "item1": "d1000000-0000-4000-8000-000000000001",
  "item2": "d1000000-0000-4000-8000-000000000002",
  "item3": "d1000000-0000-4000-8000-000000000003",
  "unknown_item": "e1000000-0000-4000-8000-000000000009",
  "invoice": "f1000000-0000-4000-8000-000000000001",
}


def make_order_customer(**overrides: Any) -> dict[str, Any]:
  return {
    "id": IDS["customer"],
    "name": "Testbrand AB",
    "email": "test@testbrand.example",
    "customer_type": "swedish_business",
    "vat_number": None,
    "vat_number_validated": False,
    "vat_number_validated_at": None,
    "personal_number": None,
    "default_payment_terms": 30,
    **overrides,
  }


def make_sales_order_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": IDS["item1"],
    "company_id": IDS["company"],
    "sales_order_id": IDS["order"],
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsulttimme",
    "quantity": 10,
    "delivered_qty": 0,
    "unit": "h",
    "unit_price": 100,
    "discount_percent": 0,
    "vat_rate": 25,
    "line_total": 1000,
    "article_id": None,
    "revenue_account": None,
    "dimensions": {},
    "created_at": "2026-09-01T08:00:00Z",
    "updated_at": "2026-09-01T08:00:00Z",
    **overrides,
  }


def make_sales_order(**overrides: Any) -> dict[str, Any]:
  return {
    "id": IDS["order"],
    "company_id": IDS["company"],
    "user_id": IDS["user"],
    "customer_id": IDS["customer"],
    "order_number": "OR-1",
    "status": "draft",
    "source_invoice_id": None,
    "order_date": "2026-09-01",
    "requested_delivery_date": None,
    "last_delivery_date": None,
    "currency": "SEK",
    "subtotal": 1000,
    "vat_amount": 250,
    "total": 1250,
    "your_reference": None,
    "our_reference": None,
    "invoice_marking": None,
    "notes": None,
    "default_dimensions": {},
    "confirmed_at": None,
    "completed_at": None,
    "cancelled_at": None,
    "created_at": "2026-09-01T08:00:00Z",
    "updated_at": "2026-09-01T08:00:00Z",
    "customer": make_order_customer(),
    "items": [make_sales_order_item()],
    **overrides,
  }
