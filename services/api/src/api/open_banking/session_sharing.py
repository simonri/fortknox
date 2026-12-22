"""One PSD2 session shared by several companies (port of src/extensions/general/enable-banking/lib/session-sharing.ts:
fetchCrossCompanyAccountContext, fanOutSessionRenewal and the renew_shared_bank_connection RPC (db_objects:
banking, python_service); ported early by banking.api.01 for the Enable Banking callback), findReusableSessions and
unclaimedAccountsFor by banking.api.03, countLiveSiblings with banking.api.04.

These run across the user's companies (the TS used the service-role client): every query filters on the user's own
rows explicitly (bank_connections.user_id, company_members).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.ledger_slots import normalize_iban
from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.psd2 import as_array, jtext, niban, promote_psd2_cash_account, upper_or_none
from api.events.pg_timestamptz import postgres_json_timestamptz
from api.transactions.bank_aggregator import ENABLE_BANKING_AGGREGATOR

log = structlog.get_logger("enable-banking/session-sharing")


@dataclass
class ForeignIbanClaim:
  company_id: str
  company_name: str | None


@dataclass
class CrossCompanyAccountContext:
  """claims: normalized IBAN -> the OTHER company of this user that already books it. deselected_ibans: IBANs the
  user deselected on saved rows elsewhere. active_company_ibans: IBANs the active company itself books (claims and
  deselections are cleaned against it)."""

  claims: dict[str, ForeignIbanClaim] = field(default_factory=dict)
  deselected_ibans: set[str] = field(default_factory=set)
  active_company_ibans: set[str] = field(default_factory=set)


async def _fetch_company_names(session: AsyncSession, company_ids: Sequence[str]) -> dict[str, str]:
  if not company_ids:
    return {}
  try:
    async with session.begin_nested():
      rows = (await session.execute(text("SELECT id, name FROM companies WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": list(company_ids)})).all()
  except DBAPIError as e:
    log.warning("company name lookup failed", error=str(e.orig))
    return {}
  return {str(r[0]): r[1] for r in rows if r[1]}


async def fetch_cross_company_account_context(
  session: AsyncSession, user_id: UUID | str, active_company_id: UUID | str, exclude_connection_id: UUID | str
) -> CrossCompanyAccountContext | None:
  """What the user's OTHER companies already do with each IBAN, for the callback's cross-company guard. None when
  any lookup failed: the caller fails closed."""
  active = str(active_company_id)
  ctx = CrossCompanyAccountContext()
  try:
    async with session.begin_nested():
      connection_rows = (
        (
          await session.execute(
            text("""SELECT id, company_id, status, accounts_data FROM bank_connections
                     WHERE user_id = :u AND id <> :x AND status IN ('active', 'pending_selection', 'expired', 'error')
                     ORDER BY id"""),
            {"u": user_id, "x": exclude_connection_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    log.error("cross-company claim lookup failed (bank_connections)", activeCompanyId=active, error=str(e.orig))  # noqa: TRY400 - the TS log.error
    return None

  # The user's live companies, the set user_company_ids() gives RLS: an archived company books nothing, so it claims nothing
  # (crm#1241), and neither does one the user has left.
  try:
    async with session.begin_nested():
      memberships = (
        await session.execute(
          text("SELECT cm.company_id FROM company_members cm JOIN companies co ON co.id = cm.company_id WHERE cm.user_id = :u AND co.archived_at IS NULL"),
          {"u": user_id},
        )
      ).all()
  except DBAPIError as e:
    log.error("cross-company claim lookup failed (company_members)", activeCompanyId=active, error=str(e.orig))  # noqa: TRY400
    return None
  member_company_ids = list(dict.fromkeys(str(r[0]) for r in memberships))

  for row in connection_rows:
    if str(row["company_id"]) not in member_company_ids:
      continue
    for account in as_array(row["accounts_data"]):
      if not isinstance(account, dict):
        continue
      iban = normalize_iban(account.get("iban"))
      if not iban:
        continue
      if account.get("enabled") is False:
        if row["status"] != "pending_selection":
          ctx.deselected_ibans.add(iban)
      elif str(row["company_id"]) == active:
        ctx.active_company_ibans.add(iban)
      elif iban not in ctx.claims:
        ctx.claims[iban] = ForeignIbanClaim(str(row["company_id"]), None)

  if member_company_ids:
    try:
      async with session.begin_nested():
        cash_rows = (
          await session.execute(
            text("""SELECT company_id, iban FROM cash_accounts
                     WHERE company_id = ANY(CAST(:ids AS uuid[])) AND enabled = true AND iban IS NOT NULL ORDER BY id"""),
            {"ids": member_company_ids},
          )
        ).all()
    except DBAPIError as e:
      log.error("cross-company claim lookup failed (cash_accounts)", activeCompanyId=active, error=str(e.orig))  # noqa: TRY400
      return None
    for company_id, raw_iban in cash_rows:
      iban = normalize_iban(raw_iban)
      if not iban:
        continue
      if str(company_id) == active:
        ctx.active_company_ibans.add(iban)
      elif iban not in ctx.claims:
        ctx.claims[iban] = ForeignIbanClaim(str(company_id), None)

  # Precedence: the active company's own standing state, then a sibling's claim, then a remembered deselection.
  for iban in ctx.active_company_ibans:
    ctx.claims.pop(iban, None)
    ctx.deselected_ibans.discard(iban)
  for iban in ctx.claims:
    ctx.deselected_ibans.discard(iban)

  if ctx.claims:
    names = await _fetch_company_names(session, list(dict.fromkeys(c.company_id for c in ctx.claims.values())))
    for claim in ctx.claims.values():
      claim.company_name = names.get(claim.company_id)
  return ctx


def _uids_duplicate(accounts: Sequence[Any]) -> bool:
  uids = [jtext(a.get("uid")) for a in accounts if isinstance(a, dict)]
  return len(uids) != len(set(uids))


async def renew_shared_bank_connection(
  session: AsyncSession,
  company_id: UUID | str,
  connection_id: UUID | str,
  source_connection_id: UUID | str,
  old_session_id: str | None,
  new_session_id: str | None,
  consent_expires: str | None,
  session_accounts: Any,
) -> dict[str, Any]:
  """The renew_shared_bank_connection RPC: move one sibling row from the old consent to the renewed one, re-pointing
  its stored account uids by uid+identity, else a unique IBAN+currency match, and re-promoting its mirrors."""
  c, cid = str(company_id), str(connection_id)
  if (
    not old_session_id
    or not new_session_id
    or old_session_id == new_session_id
    or cid == str(source_connection_id)
    or not isinstance(session_accounts, list)
    or any(not isinstance(a, dict) or not jtext(a.get("uid")) or not jtext(a.get("currency")) for a in session_accounts)
    or _uids_duplicate(session_accounts)
  ):
    raise CashAccountRpcError("BANK_RENEWAL_INPUT_INVALID", "22023")
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  found = (await session.execute(text("SELECT * FROM bank_connections WHERE company_id = :c AND id = :id"), {"c": c, "id": cid})).mappings().first()
  if found is None or found["session_id"] != old_session_id or found["status"] == "revoked" or found["superseded_by"] is not None:
    return {"applied": False, "reason": "connection-changed"}
  source = (
    await session.execute(
      text("""SELECT 1 FROM bank_connections WHERE id = :id AND session_id = :s
                AND status IN ('active','pending_selection') AND superseded_by IS NULL"""),
      {"id": source_connection_id, "s": new_session_id},
    )
  ).first()
  if source is None:
    raise CashAccountRpcError("BANK_RENEWAL_SOURCE_CHANGED", "PT409")

  next_accounts: list[Any] = []
  mirrors: list[dict[str, Any]] = []
  remapped = 0
  unmatched = 0
  for account in as_array(found["accounts_data"]):
    iban = niban(account.get("iban"))
    currency = upper_or_none(account.get("currency"))
    uid = jtext(account.get("uid"))
    same_uid = [a for a in session_accounts if jtext(a.get("uid")) == uid and upper_or_none(a.get("currency")) == currency and niban(a.get("iban")) == iban]
    provider: dict[str, Any] | None
    if len(same_uid) == 1:
      provider = next(a for a in session_accounts if jtext(a.get("uid")) == uid)
    else:
      by_iban = [a for a in session_accounts if iban is not None and niban(a.get("iban")) == iban and upper_or_none(a.get("currency")) == currency]
      if len(by_iban) > 1:
        raise CashAccountRpcError("BANK_RENEWAL_IDENTITY_AMBIGUOUS", "PT409")
      if len(by_iban) == 1:
        provider = by_iban[0]
      else:
        # A UID reused for another physical account cannot remain as an unmatched old route.
        if any(jtext(a.get("uid")) == uid for a in session_accounts):
          raise CashAccountRpcError("BANK_RENEWAL_IDENTITY_CHANGED", "PT409")
        provider = None
    if provider is None:
      unmatched += 1
      next_accounts.append(account)
      continue

    cash = (
      (
        await session.execute(
          text("SELECT * FROM cash_accounts WHERE company_id = :c AND bank_connection_id = :b AND external_uid = :u"), {"c": c, "b": cid, "u": uid}
        )
      )
      .mappings()
      .all()
    )
    if len(cash) > 1:
      raise CashAccountRpcError("BANK_RENEWAL_MIRROR_AMBIGUOUS", "PT409")
    mirror = cash[0] if cash else None
    if mirror is not None and (
      mirror["currency"] != currency or (jtext(account.get("ledger_account")) and mirror["ledger_account"] != jtext(account.get("ledger_account")))
    ):
      raise CashAccountRpcError("BANK_RENEWAL_MIRROR_CHANGED", "PT409")
    if jtext(provider.get("uid")) != uid:
      remapped += 1
    account = {**account, "uid": jtext(provider.get("uid"))}
    if mirror is not None:
      account = {**account, "ledger_account": mirror["ledger_account"]}
    next_accounts.append(account)
    if jtext(account.get("ledger_account")):
      mirrors.append(
        {
          **account,
          "bank_connection_id": cid,
          "external_uid": jtext(account.get("uid")),
          "reuse_cash_account_id": str(mirror["id"]) if mirror is not None else None,
          "expected_session_id": new_session_id,
        }
      )
  if _uids_duplicate(next_accounts):
    raise CashAccountRpcError("BANK_RENEWAL_UID_CONFLICT", "PT409")

  reuse_ids = [m["reuse_cash_account_id"] for m in mirrors if m.get("reuse_cash_account_id")]
  if reuse_ids:
    await session.execute(
      text("UPDATE cash_accounts SET external_uid = NULL WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))"), {"c": c, "ids": reuse_ids}
    )
  import json

  await session.execute(
    text("""UPDATE bank_connections SET session_id = :s, consent_expires = CAST(CAST(:exp AS text) AS timestamptz),
              accounts_data = CAST(:next AS jsonb), status = CASE WHEN status IN ('expired','error') THEN 'active' ELSE status END,
              error_message = CASE WHEN status IN ('expired','error') THEN NULL ELSE error_message END
             WHERE company_id = :c AND id = :id"""),
    {"s": new_session_id, "exp": consent_expires, "next": json.dumps(next_accounts), "c": c, "id": cid},
  )
  for payload in mirrors:
    await promote_psd2_cash_account(session, c, payload)
  return {"applied": True, "remapped": remapped, "unmatched": unmatched}


async def fan_out_session_renewal(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, int]:
  """Carry a renewed consent to every company sharing the old session (each renewal its own transaction, as each
  RPC call was). `input_`: {oldSessionId, newSessionId, consentExpires, excludeConnectionId, sessionAccounts}."""
  old_session_id = input_.get("oldSessionId")
  new_session_id = input_.get("newSessionId")
  exclude = input_["excludeConnectionId"]
  if not old_session_id or old_session_id == new_session_id:
    return {"movedCount": 0}
  try:
    async with session.begin_nested():
      siblings = (
        await session.execute(
          text("SELECT id, company_id FROM bank_connections WHERE aggregator = :a AND session_id = :s AND id <> :x AND status <> 'revoked' ORDER BY id"),
          {"a": ENABLE_BANKING_AGGREGATOR, "s": old_session_id, "x": exclude},
        )
      ).all()
  except DBAPIError as e:
    log.error("failed to load siblings for session renewal", error=str(e.orig))  # noqa: TRY400
    return {"movedCount": 0}
  if not siblings:
    return {"movedCount": 0}

  moved = 0
  for sibling_id, company_id in siblings:
    data: dict[str, Any] | None = None
    error_message: str | None = None
    try:
      async with session.begin_nested():
        data = await renew_shared_bank_connection(
          session, company_id, sibling_id, exclude, old_session_id, new_session_id, input_.get("consentExpires"), list(input_.get("sessionAccounts") or [])
        )
      await session.commit()
    except (CashAccountRpcError, DBAPIError) as e:
      error_message = str(e.orig) if isinstance(e, DBAPIError) else str(e)
    if error_message is not None or not data or not data.get("applied"):
      log.warning("shared session renewal was not applied", connectionId=str(sibling_id), error=error_message, reason=(data or {}).get("reason"))
      continue
    moved += 1
    if data.get("unmatched", 0) > 0:
      log.warning("renewed session does not cover every account a company uses", connectionId=str(sibling_id), unmatched=data["unmatched"])
  if moved > 0:
    log.info("renewed session carried to sibling connections", movedCount=moved, excludeConnectionId=str(exclude))
  return {"movedCount": moved}


# ── Reusable sessions (findReusableSessions, unclaimedAccountsFor: ported early by banking.api.03) ─────────────────

# The TS read these through the user's own client, where RLS (user_company_ids(): memberships of non-archived
# companies) scoped bank_connections, cash_accounts and companies. Here that scope is spelled out.
_USER_COMPANY_IDS = """SELECT cm.company_id FROM company_members cm JOIN companies co ON co.id = cm.company_id
                        WHERE cm.user_id = CAST(:u AS uuid) AND co.archived_at IS NULL"""

_STRIPPED_FROM_OFFER = ("ledger_account", "claimed_by_company_id", "claimed_by_company_name", "deselected_elsewhere")


def unclaimed_accounts_for(accounts: Sequence[Any], claimed_ibans: set[str] | frozenset[str]) -> list[dict[str, Any]]:
  """Accounts in a session that no cash_accounts row has claimed, by IBAN (accounts without one are never offered:
  nothing proves them unclaimed). One IBAN listed twice is offered once. The source company's choices (enabled,
  ledger, claimed_by_*, deselected_elsewhere) are dropped and the offer starts enabled."""
  out: list[dict[str, Any]] = []
  seen: set[str] = set()
  for account in accounts:
    if not isinstance(account, dict):
      continue
    iban = normalize_iban(account.get("iban"))
    if not iban or iban in claimed_ibans or iban in seen:
      continue
    seen.add(iban)
    rest = {k: v for k, v in account.items() if k not in _STRIPPED_FROM_OFFER}
    out.append({**rest, "enabled": True})
  return out


_OWN_ACCOUNT_RELEASING_STATUSES = frozenset({"expired", "revoked"})
"""Connection statuses that let go of the attaching company's OWN account: a session the bank ended or a connection the
user removed feeds nothing. Any other status may still feed it. The same rule as attach_shared_bank_session."""


async def _fetch_claimed_ibans(session: AsyncSession, user_id: str, active_company_id: str) -> set[str] | None:
  """Every IBAN a company of the user is actually syncing (enabled rows only). None when the read failed: an empty
  set would make every IBAN offerable, the one outcome this feature must never produce.

  The attaching company's own account is not a claim against itself unless a connection may still feed it. At a
  one-session bank (SEB) a sibling's new login ends this company's session, and the sibling's session then covers this
  company's account too: reusing it is the only way back that does not end the sibling's feed in turn."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(f"""SELECT ca.iban, ca.company_id, ca.bank_connection_id, bc.status
                    FROM cash_accounts ca LEFT JOIN bank_connections bc ON bc.id = ca.bank_connection_id
                   WHERE ca.company_id IN ({_USER_COMPANY_IDS}) AND ca.enabled = true AND ca.iban IS NOT NULL"""),
          {"u": user_id},
        )
      ).all()
  except DBAPIError as e:
    log.warning("claimed iban lookup failed, offering nothing", error=str(e.orig))
    return None
  claimed: set[str] = set()
  for raw, company_id, bank_connection_id, status in rows:
    # Free to move onto a shared session: no connection holds it, or the one that does feeds nothing any more. A bound
    # row whose connection cannot be read stays a claim (fail closed).
    if str(company_id) == active_company_id and (bank_connection_id is None or status in _OWN_ACCOUNT_RELEASING_STATUSES):
      continue
    iban = normalize_iban(raw)
    if iban:
      claimed.add(iban)
  return claimed


async def _fetch_iban_carriers(session: AsyncSession, user_id: str) -> dict[str, set[str]]:
  """Which companies carry each IBAN, enabled, in their connection metadata (active or pending_selection), whether
  or not a ledger is mapped yet: this closes the window between attaching a company and finishing its picker."""
  carriers: dict[str, set[str]] = {}
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(f"""SELECT company_id, accounts_data FROM bank_connections
                    WHERE user_id = CAST(:u AS uuid) AND status IN ('active', 'pending_selection')
                      AND company_id IN ({_USER_COMPANY_IDS})"""),
          {"u": user_id},
        )
      ).all()
  except DBAPIError as e:
    log.warning("iban carrier lookup failed", error=str(e.orig))
    return carriers
  for company_id, accounts_data in rows:
    for account in as_array(accounts_data):
      if not isinstance(account, dict) or account.get("enabled") is False:
        continue
      iban = normalize_iban(account.get("iban"))
      if not iban:
        continue
      carriers.setdefault(iban, set()).add(str(company_id))
  return carriers


async def find_reusable_sessions(session: AsyncSession, user_id: UUID | str, active_company_id: UUID | str) -> list[dict[str, Any]]:
  """Live sessions (status active, consent not lapsed) the user holds in OTHER companies that still have accounts to
  give: `[{connectionId, companyId, companyName, bankName, provider, sessionId, psuType, consentExpires,
  availableAccounts}]`. Empty, never an error, whenever nothing qualifies."""
  uid = str(user_id)
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text(f"""SELECT id, company_id, bank_name, provider, session_id, psu_type, consent_expires, accounts_data
                      FROM bank_connections
                     WHERE user_id = CAST(:u AS uuid) AND aggregator = :a AND status = 'active' AND company_id <> CAST(:c AS uuid)
                       AND session_id IS NOT NULL AND consent_expires > now()
                       AND company_id IN ({_USER_COMPANY_IDS})"""),
            # Only an Enable Banking session is shareable; an Open Payments consent is bound to the one company that signed it.
            {"u": uid, "c": str(active_company_id), "a": ENABLE_BANKING_AGGREGATOR},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    log.warning("reusable session lookup failed", activeCompanyId=str(active_company_id), error=str(e.orig))
    return []
  if not rows:
    return []

  claimed_ibans = await _fetch_claimed_ibans(session, uid, str(active_company_id))
  if claimed_ibans is None:
    return []
  iban_carriers = await _fetch_iban_carriers(session, uid)
  company_names = await _fetch_company_names(session, list(dict.fromkeys(str(r["company_id"]) for r in rows)))

  sessions: list[dict[str, Any]] = []
  for row in rows:
    company_id = str(row["company_id"])
    unavailable = set(claimed_ibans)
    for iban, carrier_company_ids in iban_carriers.items():
      if any(carrier != company_id for carrier in carrier_company_ids):
        unavailable.add(iban)
    available = unclaimed_accounts_for(as_array(row["accounts_data"]), unavailable)
    if not available:
      continue
    sessions.append(
      {
        "connectionId": str(row["id"]),
        "companyId": company_id,
        "companyName": company_names.get(company_id),
        "bankName": row["bank_name"],
        "provider": row["provider"],
        "sessionId": row["session_id"],
        "psuType": row["psu_type"],
        "consentExpires": postgres_json_timestamptz(row["consent_expires"]) if row["consent_expires"] is not None else None,
        "availableAccounts": available,
      }
    )
  return sessions
