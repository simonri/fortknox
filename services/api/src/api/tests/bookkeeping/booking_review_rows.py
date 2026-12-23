"""Rows the booking review tests share."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def insert_rule(session: AsyncSession, company_id: UUID, user_id: UUID, **criteria: Any) -> dict[str, Any]:
  """An active rule's first version; returns what a decision records of it."""
  row = await session.execute(
    text("""
      INSERT INTO booking_review_rules (company_id, rule_id, version, accounts, counterparty_key, counterparty_label, amount_from_sek,
                                        vat_treatment, created_by)
      VALUES (:c, gen_random_uuid(), 1, CAST(:accounts AS text[]), :key, :key, :amount, :vat, :u) RETURNING id, rule_id
    """),
    {
      "c": company_id,
      "u": user_id,
      "accounts": criteria.get("accounts"),
      "key": criteria.get("counterparty_key"),
      "amount": criteria.get("amount_from_sek"),
      "vat": criteria.get("vat_treatment"),
    },
  )
  inserted = row.one()
  return {"id": str(inserted.id), "rule_id": str(inserted.rule_id), "version": 1}


async def clear_rules(session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
  await session.execute(
    text("UPDATE booking_review_rules SET revoked_at = now(), revoked_by = :u, revoked_reason = 'archived' WHERE company_id = :c AND revoked_at IS NULL"),
    {"c": company_id, "u": user_id},
  )


async def insert_bank_row(session: AsyncSession, company_id: UUID, user_id: UUID, merchant: str = "Spotify AB", amount: int = -119) -> str:
  row = await session.execute(
    text("""
      INSERT INTO transactions (company_id, user_id, currency, amount, date, description, merchant_name, category)
      VALUES (:c, :u, 'SEK', :amount, '2026-06-01', 'KORTKÖP', :merchant, 'uncategorized') RETURNING id
    """),
    {"c": company_id, "u": user_id, "amount": amount, "merchant": merchant},
  )
  return str(row.scalar_one())
