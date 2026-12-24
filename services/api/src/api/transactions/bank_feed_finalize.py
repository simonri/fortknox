"""The finalize_open_payments_consent RPC (migration 20261012120000, db_objects: platform, python_service): a consent the bank
made valid turns its pending attempt into a connection awaiting account selection, once.

Runs in the caller's transaction, under the company's cash-account lock; bank_feed_service calls it in a savepoint, so a
refusal leaves the attempt as it was.
"""

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.configuration import bank_configuration_token, consent_accounts_valid
from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.psd2 import as_array, jtext, niban
from api.cash_accounts.supersession import scope_currency, supersede_bank_connections

# Selection and scope are owned here and by the account picker, never the caller.
_NEVER_FROM_THE_CALLER = ("ledger_account", "dedup_scope", "claimed_by_company_id", "claimed_by_company_name", "deselected_elsewhere")
_KEPT_FOR_SELECTION = ("replace_connection_id", "extended_history_days", "listing_only")


async def finalize_open_payments_consent(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str | None,
  connection_id: UUID | str,
  consent_id: str | None,
  consent_expires: str | None,
  accounts: Sequence[Any],
) -> dict[str, Any]:
  """Stores the accounts on the connection, adopts the dedup scope an Enable Banking feed used for the same account and
  supersedes older Open Payments rows of the same bank. Returns `{connection_id, accounts, superseded: [{id, session_id}],
  already_finalized}`."""
  if not consent_id or not consent_accounts_valid(accounts):
    raise CashAccountRpcError("BANK_CONSENT_INPUT_INVALID", "22023")
  c, cid = str(company_id), str(connection_id)
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
  actor = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none()
  member = (
    await session.execute(
      text("SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u AND role IN ('owner','admin','member')"), {"c": c, "u": user_id}
    )
  ).first()
  if user_id is None or (actor is not None and str(actor) != str(user_id)) or member is None:
    raise CashAccountRpcError("BANK_CONSENT_ACTOR_DENIED", "42501")
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  rows = {str(row["id"]): dict(row) for row in (await session.execute(text("SELECT * FROM bank_connections WHERE company_id = :c"), {"c": c})).mappings()}
  connection = rows.get(cid)
  if connection is None or connection["aggregator"] != "open_payments":
    raise CashAccountRpcError("BANK_CONNECTION_NOT_FOUND", "P0002")
  if connection["session_id"] != consent_id or connection["superseded_by"] is not None:
    raise CashAccountRpcError("BANK_CONSENT_CHANGED", "PT409")
  # A second poll that also saw the consent valid finds the work done.
  if connection["status"] in ("pending_selection", "active"):
    return {"connection_id": cid, "accounts": as_array(connection["accounts_data"]), "superseded": [], "already_finalized": True}
  if connection["status"] != "pending":
    raise CashAccountRpcError("BANK_CONSENT_CHANGED", "PT409")

  earlier = [
    a for id_, row in rows.items() if id_ != cid and row["aggregator"] != "open_payments" for a in as_array(row["accounts_data"]) if isinstance(a, dict)
  ]
  next_accounts: list[dict[str, Any]] = []
  preserve: list[str] = []
  for given in accounts:
    account = {key: value for key, value in given.items() if key not in _NEVER_FROM_THE_CALLER}
    iban = niban(account.get("iban"))
    if iban is not None:
      scopes = {
        jtext(a.get("dedup_scope"))
        for a in earlier
        if niban(a.get("iban")) == iban and scope_currency(a.get("currency")) == scope_currency(account["currency"]) and jtext(a.get("dedup_scope"))
      }
      if len(scopes) == 1:
        account["dedup_scope"] = scopes.pop()
        preserve.append(str(jtext(account["uid"])))
    next_accounts.append(account)

  # The selection step still needs three facts of the attempt: the Enable Banking row a switch replaces, the bank's extended
  # history window, and whether this consent only lists accounts (Svea: a second consent naming the chosen accounts follows
  # before anything can be read).
  attempt = connection["consent_attempt"]
  if isinstance(attempt, str):
    attempt = json.loads(attempt)
  kept = {key: attempt[key] for key in _KEPT_FOR_SELECTION if attempt.get(key) is not None} if isinstance(attempt, dict) else {}
  await session.execute(
    text("""UPDATE bank_connections SET status = 'pending_selection', accounts_data = CAST(:accounts AS jsonb),
              consent_expires = :expires, authorization_id = NULL, error_message = NULL,
              consent_attempt = CAST(:attempt AS jsonb)
             WHERE company_id = :c AND id = :id"""),
    {
      "accounts": json.dumps(next_accounts),
      "expires": datetime.fromisoformat(consent_expires) if consent_expires else None,
      "attempt": json.dumps({"selection": kept}) if kept else None,
      "c": c,
      "id": cid,
    },
  )
  superseded = await supersede_bank_connections(session, c, user_id, cid, await bank_configuration_token(session, c), consent_id, preserve)
  return {"connection_id": cid, "accounts": superseded["accounts"], "superseded": superseded["superseded"], "already_finalized": False}
