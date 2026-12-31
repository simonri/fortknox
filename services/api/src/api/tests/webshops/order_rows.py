"""Webshop order rows and their neighbours for the order route tests (Accounted's makeOrderRow, inserted)."""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.models.user import User
from api.tests.webshops.conftest import insert
from sqlalchemy.ext.asyncio import AsyncSession


async def insert_order(session: AsyncSession, company_id: UUID, user: User, **overrides: Any) -> UUID:
  """A paid 500 kr order incl. 25 % moms; `overrides` are webshop_orders columns."""
  order_id = uuid4()
  values: dict[str, Any] = {
    "id": order_id,
    "company_id": company_id,
    "user_id": user.id,
    "platform": "woocommerce",
    "store_scope": "butik.example.se",
    "store_label": "Butiken",
    "row_type": "order",
    "external_id": f"woo_butik.example.se_order_{order_id}",
    "platform_order_id": "1001",
    "order_number": "1001",
    "status": "processing",
    "is_paid": True,
    "order_date": date(2026, 8, 1),
    "paid_date": date(2026, 8, 1),
    "currency": "SEK",
    "total": Decimal(500),
    "total_tax": Decimal(100),
    "total_sek": Decimal(500),
    "exchange_rate": Decimal(1),
    "vat_breakdown": [{"rate": 25, "net": 400, "tax": 100}],
    "line_items": [{"name": "Produkt A", "quantity": 2, "total": 400, "total_tax": 100, "vat_rate": 25}],
    "payment_method": "swish",
    "payment_method_title": "Swish",
    **overrides,
  }
  values |= {column: json.dumps(values[column]) for column in ("vat_breakdown", "line_items")}
  return await insert(session, "webshop_orders", **values)
