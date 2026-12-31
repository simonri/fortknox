"""Point-of-sale connection and day rows (the `seed()` of Accounted's pos-sales tests, inserted)."""

import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

from api.tests.webshops.conftest import insert
from api.tests.webshops.pos_day_model import pos_day
from sqlalchemy.ext.asyncio import AsyncSession

SHA = "a" * 64


async def insert_pos_connection(session: AsyncSession, company_id: UUID, *, settings: Mapping[str, Any] | None = None, **overrides: Any) -> UUID:
  values: dict[str, Any] = {
    "company_id": company_id,
    "provider": "heynow",
    "provider_name": "Heynow",
    "venue_ref": uuid4().hex[:16],
    "venue_name": "Restaurang Exempel",
    "connection_handle": f"pos_{uuid4().hex}",
    "status": "active",
    "sync_from": date(2026, 9, 1),
    "settings": json.dumps(settings or {}),
    **({"ended_at": datetime.now(UTC)} if overrides.get("status") == "disconnected" else {}),
    **overrides,
  }
  return await insert(session, "pos_connections", **values)


async def insert_pos_day(session: AsyncSession, company_id: UUID, connection_id: UUID, model: Mapping[str, Any] | None = None, **overrides: Any) -> UUID:
  """`model` is the day as Connect answered it; the summary columns follow from it."""
  day = model or pos_day()
  values: dict[str, Any] = {
    "company_id": company_id,
    "connection_id": connection_id,
    "business_date": date.fromisoformat(day["businessDate"]),
    "status": "ready",
    **{key: day["sales"][key] for key in ("gross", "net", "vat")},
    "tips": day["tips"],
    "receipt_count": day["receiptCount"],
    "tenders": json.dumps(day["tenders"]),
    "vat_groups": json.dumps(day["vatGroups"]),
    "day": json.dumps(day),
    "raw_body": '{"receipts":[]}',
    "raw_content_type": "application/json",
    "raw_sha256": SHA,
    "fetched_at": datetime(2026, 10, 1, 4, 15, tzinfo=UTC),
    **overrides,
  }
  return await insert(session, "pos_sales_days", **values)
