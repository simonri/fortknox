"""Reusing a shared Enable Banking consent in another company: the port of the `attach_shared_bank_session` RPC
(db_objects: auth, python_service; migration 20260922080840_attach_shared_bank_session_atomically, at its head body of
20261125120100_attach_shared_session_own_released_account).

Session reuse is a checked insertion, not a new bank authorization. Every non-archived company the actor is a member
of is locked with the kept SQL helper `lock_cash_account_company` (in company-id order) before the current IBAN claims
are evaluated, then the source connection's accounts that no company of the actor already claims are copied into a new
`pending_selection` connection of the target company. Only an Enable Banking session is a source. The attaching
company's own enabled cash account claims its IBAN only while a connection may still feed it: it is released when no
connection holds it, or when the one that does is 'expired' or 'revoked' (at a one-session bank a sibling's new login
ended this company's session). IBANs compare through the kept SQL `normalize_iban`, the one normalization. The kept
trigger `guard_bank_provider_session_claim` still runs on that insert, so a session whose revocation was claimed
(api.auth.bank_session_revocation) cannot be re-attached.

Like the RPC (SECURITY INVOKER), it runs in the caller's transaction. Accounted's `auth.uid()` is `app.user_id`
(app.current_user_id()): a signed-in caller may only attach as itself; the API's own calls (no user in the context,
the service role's case) name the actor explicitly. banking's port of src/lib/cash-accounts/configuration.ts
attachSharedBankSession calls this and keeps its receipt check.
"""

import json
import re
from datetime import datetime
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_WRITER_ROLES = ("owner", "admin", "member")
_STRIPPED_KEYS = ("ledger_account", "claimed_by_company_id", "claimed_by_company_name", "deselected_elsewhere")
_CURRENCY = re.compile(r"[A-Z]{3}")


class BankSessionAttachError(Exception):
  """One of the RPC's own `RAISE EXCEPTION ... USING ERRCODE`: the message and its SQLSTATE."""

  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


class AttachReceipt(TypedDict):
  connection_id: str
  account_count: int
  bank_name: str | None
  consent_expires: datetime | None


def _text(value: Any) -> str | None:
  """jsonb ->> key: a JSON string as itself, any other non-null JSON value as its text."""
  if value is None:
    return None
  if isinstance(value, str):
    return value
  if isinstance(value, bool):
    return "true" if value else "false"
  return json.dumps(value)


def _denied() -> BankSessionAttachError:
  return BankSessionAttachError("BANK_ATTACH_ACTOR_DENIED", "42501")


async def _visible_companies(session: AsyncSession, user_id: UUID) -> list[UUID]:
  rows = await session.execute(
    text("""
      SELECT cm.company_id FROM company_members cm JOIN companies c ON c.id = cm.company_id
       WHERE cm.user_id = :u AND c.archived_at IS NULL
       ORDER BY cm.company_id
    """),
    {"u": user_id},
  )
  return list(rows.scalars())


async def _is_writer(session: AsyncSession, company_id: UUID, user_id: UUID) -> bool:
  return bool(
    (
      await session.execute(
        text("SELECT EXISTS (SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u AND role = ANY(:roles))"),
        {"c": company_id, "u": user_id, "roles": list(_WRITER_ROLES)},
      )
    ).scalar_one()
  )


async def attach_shared_bank_session(session: AsyncSession, company_id: UUID, user_id: UUID | None, source_connection_id: UUID) -> AttachReceipt:
  """Attach the actor's live consent `source_connection_id` (a connection of another of its companies) to
  `company_id` as a new pending_selection connection. Raises BankSessionAttachError with the RPC's codes:
  BANK_ATTACH_ACTOR_DENIED (42501), BANK_ATTACH_MEMBERSHIP_CHANGED / BANK_ATTACH_ALREADY_CONNECTED /
  BANK_ATTACH_SOURCE_INVALID (PT409), BANK_REUSABLE_SESSION_NOT_FOUND (P0002)."""
  caller = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one()
  if user_id is None or (caller is not None and str(caller) != str(user_id)):
    raise _denied()

  companies = await _visible_companies(session, user_id)
  if company_id not in companies or not await _is_writer(session, company_id, user_id):
    raise _denied()
  for company in companies:
    await session.execute(text("SELECT lock_cash_account_company(:c)"), {"c": company})
  # A membership/archival change during acquisition requires a fresh request.
  if await _visible_companies(session, user_id) != companies:
    raise BankSessionAttachError("BANK_ATTACH_MEMBERSHIP_CHANGED", "PT409")
  if not await _is_writer(session, company_id, user_id):
    raise _denied()

  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = ANY(:cs) ORDER BY id FOR UPDATE"), {"cs": companies})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = ANY(:cs) ORDER BY id FOR UPDATE"), {"cs": companies})

  source: Any = (
    await session.execute(
      text("""
        SELECT *, jsonb_typeof(coalesce(accounts_data, '[]')) AS accounts_type FROM bank_connections
         WHERE id = :id AND company_id = ANY(:cs) AND company_id <> :c AND user_id = :u
           AND status = 'active' AND session_id IS NOT NULL AND consent_expires > clock_timestamp()
           AND superseded_by IS NULL AND aggregator = 'enable_banking'
      """),
      {"id": source_connection_id, "cs": companies, "c": company_id, "u": user_id},
    )
  ).first()
  if source is None:
    raise BankSessionAttachError("BANK_REUSABLE_SESSION_NOT_FOUND", "P0002")

  already = (
    await session.execute(
      text("SELECT EXISTS (SELECT 1 FROM bank_connections WHERE company_id = :c AND provider = :p AND status IN ('active', 'pending_selection'))"),
      {"c": company_id, "p": source.provider},
    )
  ).scalar_one()
  if already:
    raise BankSessionAttachError("BANK_ATTACH_ALREADY_CONNECTED", "PT409")
  if source.accounts_type != "array":
    raise BankSessionAttachError("BANK_ATTACH_SOURCE_INVALID", "PT409")

  # The IBANs the actor's companies already claim: enabled cash accounts (the attaching company's own only while a
  # connection may still feed it; an unreadable binding stays a claim), and enabled accounts of the actor's live
  # connections outside the source's company.
  claimed_cash = (
    await session.execute(
      text("""
        SELECT DISTINCT normalize_iban(c.iban) FROM cash_accounts c
         WHERE c.company_id = ANY(:cs) AND c.enabled
           AND (c.company_id <> :c OR (c.bank_connection_id IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM bank_connections fb WHERE fb.id = c.bank_connection_id
               AND fb.company_id = :c AND fb.status IN ('expired', 'revoked'))))
      """),
      {"cs": companies, "c": company_id},
    )
  ).scalars()
  claimed_connections = (
    await session.execute(
      text("""
        SELECT DISTINCT normalize_iban(a->>'iban')
          FROM bank_connections b, LATERAL jsonb_array_elements(coalesce(b.accounts_data, '[]')) a
         WHERE b.company_id = ANY(:cs) AND b.company_id <> :source_company AND b.user_id = :u
           AND b.status IN ('active', 'pending_selection') AND coalesce((a->>'enabled')::boolean, true)
      """),
      {"cs": companies, "source_company": source.company_id, "u": user_id},
    )
  ).scalars()
  claimed = {iban for iban in [*claimed_cash, *claimed_connections] if iban is not None}
  # normalize_iban(v_account->>'iban') of each source account, in array order.
  source_ibans = (
    await session.execute(
      text("""
        SELECT normalize_iban(t.a->>'iban')
          FROM bank_connections b, LATERAL jsonb_array_elements(coalesce(b.accounts_data, '[]')) WITH ORDINALITY AS t(a, n)
         WHERE b.id = :id
         ORDER BY t.n
      """),
      {"id": source_connection_id},
    )
  ).scalars()

  accounts: list[dict[str, Any]] = []
  seen: list[str] = []
  for account, iban in zip(source.accounts_data or [], source_ibans, strict=True):
    # Preserve the existing conservative offer rule: no no-IBAN accounts, and at most one resource per IBAN even for
    # multi-currency resources.
    if iban is None or iban in seen or iban in claimed:
      continue
    uid = _text(account.get("uid"))
    if not uid or not _CURRENCY.fullmatch(_text(account.get("currency")) or "") or any(_text(a.get("uid")) == uid for a in accounts):
      raise BankSessionAttachError("BANK_ATTACH_SOURCE_INVALID", "PT409")
    seen.append(iban)
    accounts.append({**{k: v for k, v in account.items() if k not in _STRIPPED_KEYS}, "enabled": True})
  if not accounts:
    raise BankSessionAttachError("BANK_REUSABLE_SESSION_NOT_FOUND", "P0002")

  # The kept provider-session guard checks the canonical Enable Banking revocation marker and serializes this new
  # holder against the provider DELETE.
  connection_id = (
    await session.execute(
      text("""
        INSERT INTO bank_connections (company_id, user_id, provider, bank_name, session_id, psu_type, consent_expires, accounts_data, status)
        VALUES (:c, :u, :provider, :bank_name, :session_id, :psu_type, :consent_expires, CAST(:accounts AS jsonb), 'pending_selection')
        RETURNING id
      """),
      {
        "c": company_id,
        "u": user_id,
        "provider": source.provider,
        "bank_name": source.bank_name,
        "session_id": source.session_id,
        "psu_type": source.psu_type,
        "consent_expires": source.consent_expires,
        "accounts": json.dumps(accounts),
      },
    )
  ).scalar_one()
  return {"connection_id": str(connection_id), "account_count": len(accounts), "bank_name": source.bank_name, "consent_expires": source.consent_expires}
