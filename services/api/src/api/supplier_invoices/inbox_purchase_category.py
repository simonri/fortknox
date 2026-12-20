"""What an inbox item bought (src/lib/categories/inbox-purchase-category.ts, purchasing.api.07).

Stub for documents.delta.02 (getInboxItem's purchase_category, stubs/documents.csv). It does not raise: getInboxItem
reads it on every detail, and a raise would fail the whole read, so until purchasing ports it every row answers no
category (null), as a row with nothing to go on does (DECISIONS).
"""

from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession


async def resolve_inbox_purchase_categories(session: AsyncSession, company_id: Any, rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any] | None]:
  """The purchase category of each row, keyed by row id; null for a row with nothing to go on."""
  return {str(row["id"]): None for row in rows}
