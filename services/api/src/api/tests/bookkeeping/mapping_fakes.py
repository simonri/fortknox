"""Shared fixtures for the mapping-engine tests (bookkeeping.api.06).

Accounted's tests fed the mapping_rules rows through a Supabase mock; here they are rows of the migrated database,
inserted for the seeded company (`insert_rule`), and the engine reads them with its real query. Where the TS mocked
booking-templates / counterparty-templates / own-account-detector, the same module functions are replaced.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.tests.fixtures.accounted_rows import make_transaction as make_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_RULE_DEFAULTS: dict[str, Any] = {
  "rule_name": "Pattern rule",
  "rule_type": "description_pattern",
  "priority": 100,
  "mcc_codes": None,
  "merchant_pattern": None,
  "description_pattern": None,
  "amount_min": None,
  "amount_max": None,
  "debit_account": "6540",
  "credit_account": "1930",
  "vat_treatment": None,
  "vat_debit_account": None,
  "vat_credit_account": None,
  "risk_level": "LOW",
  "default_private": False,
  "requires_review": False,
  "confidence_score": 0.9,
  "capitalization_threshold": None,
  "capitalized_debit_account": None,
  "is_active": True,
  "source": "system",
  "user_description": None,
  "template_id": None,
}


async def insert_rule(session: AsyncSession, company_id: UUID | None, **overrides: Any) -> UUID:
  """A mapping_rules row (the TS tests' makeRule defaults). rule_type 'description', which the TS fixture used, is not
  a value the table's CHECK allows; the engine never reads rule_type, so 'description_pattern' stands in for it."""
  values = {key: Decimal(repr(v)) if isinstance(v, float) else v for key, v in {**_RULE_DEFAULTS, **overrides}.items()}
  if values["rule_type"] == "description":
    values["rule_type"] = "description_pattern"
  rule_id = uuid4()
  columns = ", ".join(values)
  params = ", ".join(f":{key}" for key in values)
  await session.execute(
    text(f"INSERT INTO mapping_rules (id, company_id, {columns}) VALUES (:id, :company_id, {params})"),
    {"id": rule_id, "company_id": company_id, **values},
  )
  return rule_id
