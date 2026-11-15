"""Sender identity for invoice mail from a company's own sending domain; port of src/lib/email/invoice-sender.ts."""

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.companies import service as companies
from api.mailer.domain_name import is_reserved_sender_domain, is_valid_hostname
from api.models.tenancy import CompanySendingDomain

# src/lib/entitlements/keys.ts CAPABILITY.custom_sender_domain
CAPABILITY_CUSTOM_SENDER_DOMAIN = "custom_sender_domain"


@dataclass(frozen=True, slots=True)
class InvoiceSenderIdentity:
  """The From header's display name and address. Only used when a company has opted in to its own sending
  domain; otherwise invoice mail keeps the platform sender."""

  name: str
  address: str


class SenderRow(Protocol):
  domain: str
  status: Any
  enabled: bool
  sender_local_part: str
  sender_name: str | None


def build_sender_address(local_part: str, domain: str) -> str:
  """`<local>@<domain>`; pure, so the address shape is unit-testable."""
  return f"{local_part}@{domain}"


def sender_from_row(row: SenderRow | None, company_name: str | None) -> InvoiceSenderIdentity | None:
  """Pure mapping from a sending-domain row to the From identity, or None when the row must not change the sender
  (unverified, paused, or missing). Falls back to the company name when no explicit sender name is stored."""
  if row is None or row.status != "verified" or not row.enabled:
    return None
  # Last line of defense at send time: never send as a platform domain, and never trust a row whose domain is not a
  # plain hostname, whatever the DB says (the claim/verify paths and the tenant guard trigger enforce this earlier;
  # a tampered row must still not reach the From header).
  domain = row.domain.lower()
  if not is_valid_hostname(domain) or is_reserved_sender_domain(domain):
    return None
  name = js_trim(row.sender_name if row.sender_name is not None else company_name if company_name is not None else "")
  if not name:
    return None
  return InvoiceSenderIdentity(name=name, address=build_sender_address(row.sender_local_part, row.domain))


async def resolve_invoice_sender(session: AsyncSession, company_id: UUID | str, company_name: str | None) -> InvoiceSenderIdentity | None:
  """Resolve the From identity for a company's invoice email.

  None in every case where the platform sender should be used: no sending-domain row, not verified, paused, no
  capability grant (the opt-in can lapse), or any read error. Never raises: a sender lookup failure must never stop
  an invoice from going out. The table read runs first because most companies have no row; the entitlement check
  only runs for opted-in companies.
  """
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          select(CompanySendingDomain)
          .where(CompanySendingDomain.company_id == company_id)
          .where(CompanySendingDomain.status == "verified")
          .where(CompanySendingDomain.enabled.is_(True))
        )
      ).scalar_one_or_none()
    if row is None:
      return None

    sender = sender_from_row(row, company_name)
    if sender is None:
      return None

    entitled = await companies.has_capability(session, company_id, CAPABILITY_CUSTOM_SENDER_DOMAIN)
    return sender if entitled else None
  except Exception:
    return None
