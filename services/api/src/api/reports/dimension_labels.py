"""A line's dimension tags as text in an export (port of src/lib/reports/dimension-labels.ts)."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_to_number


async def load_dimension_names(session: AsyncSession, company_id: UUID | str) -> dict[str, str]:
  """loadDimensionNames: the registry's names by SIE number ('1' is Kostnadsställe, '6' Projekt). Read-only: it never seeds
  the system dimensions the way the registry service does."""
  rows = await session.execute(text("SELECT sie_dim_no, name FROM dimensions WHERE company_id = CAST(:c AS uuid) ORDER BY sie_dim_no"), {"c": str(company_id)})
  return {str(row.sie_dim_no): row.name for row in rows}


def format_line_dimensions(dimensions: Mapping[str, Any] | None, names: Mapping[str, str]) -> str:
  """formatLineDimensions: "Kostnadsställe KS01, Projekt P100" in SIE number order. A number the registry does not name reads
  "20: X1", so a tag is never dropped from the export. Empty for an untagged line."""
  tags = [(dim_no, code) for dim_no, code in (dimensions or {}).items() if isinstance(code, str) and code.strip()]
  return ", ".join(f"{names[n]} {code}" if names.get(n) else f"{n}: {code}" for n, code in sorted(tags, key=lambda tag: js_to_number(tag[0])))
