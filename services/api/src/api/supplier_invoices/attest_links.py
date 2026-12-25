"""The attest mail's Godkänn / Neka link: port of src/lib/supplier-invoices/attest-links.ts (ported early by
purchasing.api.07).

When an invoice that needs attest is registered, each attester gets a mail with a link to /attest/<token>, where they see
the invoice (its PDF and amount) and decide without logging in. The token is a credential (api.transactions.bank_feed_invites):
sha256-hashed at rest, valid 7 days, one per attester per invoice, consumed by the decision. A rejection by anyone ends
the round and consumes every open link of the invoice (attest_service.py). The decision is recorded as the attester's,
with source 'email_link', through the same service as the dashboard.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.supplier_invoices.attest_batches import TokenRefusal, resolve_token_row
from api.transactions.bank_feed_invites import generate_invite_token

ATTEST_LINK_TTL_DAYS = 7

type AttestLinkRow = dict[str, Any]
"""A supplier_invoice_attest_links row, ids and times as texts (pg_row)."""

_LINK_COLUMNS = "id, company_id, supplier_invoice_id, attester_user_id, expires_at, mail_sent_at, consumed_at, created_at"


def attest_link_url(base_url: str, token: str, decision: Literal["approve", "reject"] | None = None) -> str:
  """The page an attester opens: `<base>/attest/<token>`, with the decision the mail's button chose."""
  url = f"{base_url.rstrip('/')}/attest/{token}"
  return f"{url}?beslut={'godkann' if decision == 'approve' else 'neka'}" if decision else url


@dataclass(frozen=True, slots=True)
class MintedAttestLink:
  """`token` is the clear one: only the URL and the mail carry it; never store or log it."""

  link_id: str
  token: str
  expires_at: datetime


async def _write(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise result.error
  return result.rows


async def mint_attest_link(
  session: AsyncSession, company_id: UUID | str, invoice_id: str, attester_user_id: str, *, now: datetime | None = None
) -> MintedAttestLink:
  """A new link for one attester on one invoice. An open link of the same pair is consumed first: the database keeps one
  open link per pair, and the newest mail is the one that works."""
  at = now or datetime.now(UTC)
  params = {"c": str(company_id), "i": invoice_id, "a": attester_user_id}
  await _write(
    session,
    """UPDATE supplier_invoice_attest_links SET consumed_at = :now
        WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:i AS uuid) AND attester_user_id = CAST(:a AS uuid) AND consumed_at IS NULL""",
    {**params, "now": at},
  )
  token, token_hash = generate_invite_token()
  expires_at = at + timedelta(days=ATTEST_LINK_TTL_DAYS)
  rows = await _write(
    session,
    """INSERT INTO supplier_invoice_attest_links (company_id, supplier_invoice_id, attester_user_id, token_hash, expires_at)
       VALUES (CAST(:c AS uuid), CAST(:i AS uuid), CAST(:a AS uuid), :hash, :expires) RETURNING id""",
    {**params, "hash": token_hash, "expires": expires_at},
  )
  return MintedAttestLink(link_id=str(rows[0]["id"]), token=token, expires_at=expires_at)


async def resolve_attest_link(session: AsyncSession, token: str, *, now: datetime | None = None) -> AttestLinkRow | TokenRefusal:
  """The link a clear token from the public surface opens, or why not."""
  return await resolve_token_row(session, "supplier_invoice_attest_links", _LINK_COLUMNS, token, now)


async def consume_attest_link(session: AsyncSession, link_id: str) -> None:
  """The decision is made: the link has done its work."""
  await _write(
    session,
    "UPDATE supplier_invoice_attest_links SET consumed_at = clock_timestamp() WHERE id = CAST(:id AS uuid) AND consumed_at IS NULL",
    {"id": link_id},
  )


async def mark_attest_link_mailed(session: AsyncSession, link_id: str) -> None:
  """The link went out by mail: the row records when."""
  await _write(session, "UPDATE supplier_invoice_attest_links SET mail_sent_at = clock_timestamp() WHERE id = CAST(:id AS uuid)", {"id": link_id})
