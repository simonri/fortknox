"""The company's Open Payments connection to the bank a fresh Enable Banking connect names (port of
src/extensions/general/enable-banking/lib/open-payments-sibling.ts, ported early by banking.delta.07)."""

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.bank_aggregator import LIVE_CONNECTION_STATUSES, OPEN_PAYMENTS_AGGREGATOR
from api.transactions.bank_feed_coverage import bank_covered_by_open_payments
from api.transactions.bank_feed_match import match_bank_by_name


async def find_open_payments_sibling(session: AsyncSession, company_id: str, bank_name: str) -> dict[str, str] | None:
  """findOpenPaymentsSibling: `{id, bank_name}` or None. Such a connection holds that bank's accounts until it is removed,
  so a second login there through Enable Banking goes through at the bank and is then refused at the callback
  (BANK_CALLBACK_MIRROR_CLAIMED): the person signs with BankID for nothing. Matched as the switch campaign matches the
  two services' bank names, and only for a bank Open Payments reaches, so "Nordea First Card" never counts as "Nordea"."""
  if not bank_covered_by_open_payments(bank_name):
    return None
  async with session.begin_nested():
    rows = (
      await session.execute(
        text("SELECT id, bank_name FROM bank_connections WHERE company_id = CAST(:c AS uuid) AND aggregator = :a AND status = ANY(:s)"),
        {"c": company_id, "a": OPEN_PAYMENTS_AGGREGATOR, "s": list(LIVE_CONNECTION_STATUSES)},
      )
    ).all()
  banks: list[dict[str, Any]] = [{"id": str(row.id), "name": row.bank_name} for row in rows if row.bank_name]
  match = match_bank_by_name(bank_name, banks)
  return {"id": match["id"], "bank_name": match["name"]} if match else None


def open_payments_sibling_message(sibling: dict[str, str]) -> str:
  """What the connect answers instead of sending the person to the bank."""
  return (
    f"{sibling['bank_name']} är redan kopplad med BankID under Ny bankkoppling på den här sidan. Koppla bort den där först om du vill koppla banken på nytt."
  )
