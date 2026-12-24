"""Bank configuration transactions (port of src/lib/cash-accounts/configuration.ts, in part: readBankConfiguration,
readBankCallbackConfiguration, finalizeBankCallback and buildBankChartAccounts, with the read_bank_configuration,
bank_configuration_token, read_bank_callback_configuration and finalize_bank_callback RPCs (db_objects: banking,
python_service); ported early by banking.api.01 for the Enable Banking callback). saveBankAccountSelection (with the
save_bank_account_selection RPC), disconnectBankConnection (its RPC is mcp's) and attachSharedBankSession (its RPC is
api.auth.bank_session_attach) were ported early by banking.api.03 for the Enable Banking routes.

The token is a fingerprint of the company's whole bank configuration (connections, cash rows, posted 19xx ledgers):
a write that read it earlier refuses with PT409 when anything changed in between.
"""

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.billing import service as billing_service
from api.cash_accounts import supersession
from api.cash_accounts.ledger_slots import bank_ledger_name
from api.cash_accounts.manage import CashAccountRpcError, cash_account_refusal_detail, cash_account_retirement_dependencies
from api.cash_accounts.psd2 import as_array, jbool, jtext, niban, nospace, promote_psd2_cash_account, set_cash_account_primary, upper_or_none
from api.cash_accounts.selection_refusal import named_selection_refusal, parse_selection_refusal_detail
from api.common.structured_errors import has_error_entry
from api.common.user_facing import user_facing
from api.events.pg_timestamptz import postgres_json_timestamptz
from api.sie import service as sie_service

_OBSERVATIONS = ("balance", "available_balance", "balance_updated_at", "accepted_history_days")

_TOKEN_SQL = """
  SELECT encode(extensions.digest(jsonb_build_object('version', 1, 'company', CAST(:c AS uuid),
    'connections', (SELECT coalesce(jsonb_agg(public.bank_connection_configuration_state(to_jsonb(b)) ORDER BY b.id), '[]')
      FROM public.bank_connections b WHERE b.company_id = :c),
    'cash', (SELECT coalesce(jsonb_agg(to_jsonb(c) - public.cash_account_observation_keys() ORDER BY c.id), '[]')
      FROM public.cash_accounts c WHERE c.company_id = :c),
    'posted_ledgers', (SELECT coalesce(jsonb_agg(account_number ORDER BY account_number), '[]') FROM (
      SELECT DISTINCT l.account_number FROM public.journal_entry_lines l JOIN public.journal_entries j ON j.id = l.journal_entry_id
      WHERE j.company_id = :c AND j.status IN ('posted','reversed') AND l.account_number ~ '^19[0-9]{2}$'
    ) ledgers)
  )::text, 'sha256'), 'hex')
"""


async def bank_configuration_token(session: AsyncSession, company_id: UUID | str) -> str:
  """The bank_configuration_token(p_company_id) SQL function (SET TimeZone TO 'UTC' for its duration, as the
  function's own SET clause did: to_jsonb prints the timestamps in the session zone)."""
  previous = (await session.execute(text("SELECT current_setting('TimeZone')"))).scalar_one()
  await session.execute(text("SELECT set_config('TimeZone', 'UTC', true)"))
  try:
    return (await session.execute(text(_TOKEN_SQL), {"c": str(company_id)})).scalar_one()
  finally:
    await session.execute(text("SELECT set_config('TimeZone', :tz, true)"), {"tz": previous})


async def read_bank_configuration_rpc(session: AsyncSession, company_id: UUID | str, connection_id: UUID | str) -> dict[str, Any]:
  """The read_bank_configuration RPC: `{token, connection: {id, status, accounts_data, session_id, bank_name, aggregator, bic}}`."""
  row = (
    (await session.execute(text("SELECT * FROM bank_connections WHERE company_id = :c AND id = :id"), {"c": str(company_id), "id": str(connection_id)}))
    .mappings()
    .first()
  )
  if row is None:
    raise CashAccountRpcError("BANK_CONNECTION_NOT_FOUND", "P0002")
  return {
    "token": await bank_configuration_token(session, company_id),
    "connection": {
      "id": str(row["id"]),
      "status": row["status"],
      "accounts_data": row["accounts_data"],
      "session_id": row["session_id"],
      "bank_name": row["bank_name"],
      "aggregator": row["aggregator"],
      "bic": row["bic"],
    },
  }


async def read_bank_configuration(session: AsyncSession, company_id: UUID | str, connection_id: UUID | str) -> dict[str, Any]:
  data = await read_bank_configuration_rpc(session, company_id, connection_id)
  if not data or not data.get("token") or not data.get("connection"):
    raise RuntimeError("Bank configuration snapshot missing")
  return data


async def read_bank_callback_configuration(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, connection_id: UUID | str, oauth_state: str
) -> dict[str, Any]:
  """Read the OAuth attempt before exchanging its single-use provider code (the read_bank_callback_configuration
  RPC): PT409 BANK_CALLBACK_CHANGED when the attempt is no longer this user's pending one."""
  attempt = (
    await session.execute(
      text("""SELECT 1 FROM bank_connections WHERE id = :id AND company_id = :c AND user_id = :u AND oauth_state = :s
                AND status IN ('pending','expired','error') AND superseded_by IS NULL"""),
      {"id": str(connection_id), "c": str(company_id), "u": str(user_id), "s": oauth_state},
    )
  ).first()
  member = (
    await session.execute(
      text("SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u AND role IN ('owner','admin','member')"),
      {"c": str(company_id), "u": str(user_id)},
    )
  ).first()
  if attempt is None or member is None:
    raise CashAccountRpcError("BANK_CALLBACK_CHANGED", "PT409")
  data = await read_bank_configuration_rpc(session, company_id, connection_id)
  connection = (data or {}).get("connection") or {}
  accounts = connection.get("accounts_data")
  if not data or not data.get("token") or connection.get("id") != str(connection_id) or (accounts is not None and not isinstance(accounts, list)):
    raise RuntimeError("Bank callback snapshot missing")
  return {**data, "connection": {**data["connection"], "accounts_data": accounts if accounts is not None else []}}


def build_bank_chart_accounts(company_id: UUID | str, user_id: UUID | str, selections: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """Chart rows for the selected ledgers: BAS names, or the currency's bank ledger label; bank display names stay on
  cash_accounts."""
  mappings = []
  for selection in selections:
    ledger = selection.get("ledger_account")
    if not ledger:
      continue
    name = bank_ledger_name(selection["currency"])
    mappings.append(
      {
        "sourceAccount": ledger,
        "targetAccount": ledger,
        "sourceName": name,
        "targetName": name,
        "confidence": 1,
        "matchType": "exact",
        "isOverride": False,
      }
    )
  return sie_service.build_sie_account_rows(company_id, user_id, mappings)


def consent_accounts_valid(accounts: Any) -> bool:
  """The accounts a consent RPC takes: objects with a unique uid, a three-letter currency and a boolean `enabled`."""
  if not isinstance(accounts, list):
    return False
  for a in accounts:
    if (
      not isinstance(a, dict)
      or not jtext(a.get("uid"))
      or not re.fullmatch(r"[A-Z]{3}", jtext(a.get("currency")) or "")
      or not isinstance(a.get("enabled"), bool)
    ):
      return False
  uids = [jtext(a.get("uid")) for a in accounts]
  return len(uids) == len(set(uids))


def _mirrors_valid(mirrors: Any, accounts: list[Any]) -> bool:
  if not isinstance(mirrors, list):
    return False
  account_uids = {jtext(a.get("uid")) for a in accounts}
  for m in mirrors:
    if not isinstance(m, dict) or not re.fullmatch(r"19[0-9]{2}", jtext(m.get("ledger_account")) or "") or jtext(m.get("uid")) not in account_uids:
      return False
  uids = [jtext(m.get("uid")) for m in mirrors]
  ledgers = [jtext(m.get("ledger_account")) for m in mirrors]
  return len(uids) == len(set(uids)) and len(ledgers) == len(set(ledgers))


async def finalize_bank_callback_rpc(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str | None,
  connection_id: UUID | str,
  oauth_state: str | None,
  expected_token: str | None,
  session_id: str | None,
  consent_expires: str | None,
  accounts: Any,
  mirrors: Any,
  chart_accounts: Any,
  no_iban_pairs: Any,
) -> dict[str, Any]:
  """The finalize_bank_callback RPC: commit the consent, the carried observations and choices, the chart rows, the
  supersession and every intended mirror under one company lock. Returns `{connection: {id, company_id, user_id,
  bank_name}, old_session_id, accounts, superseded}`."""
  c, cid = str(company_id), str(connection_id)
  mirror_uids = {jtext(m.get("uid")) for m in mirrors} if isinstance(mirrors, list) else set()
  if (
    not oauth_state
    or not session_id
    or not consent_accounts_valid(accounts)
    or not _mirrors_valid(mirrors, accounts if isinstance(accounts, list) else [])
    or not isinstance(chart_accounts, list)
    or not isinstance(no_iban_pairs, dict)
    or any(a.get("enabled") and jtext(a.get("uid")) not in mirror_uids for a in accounts)
  ):
    raise CashAccountRpcError("BANK_CALLBACK_INPUT_INVALID", "22023")
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
  actor = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none()
  member = (
    await session.execute(
      text("SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u AND role IN ('owner','admin','member')"), {"c": c, "u": user_id}
    )
  ).first()
  if user_id is None or (actor is not None and str(actor) != str(user_id)) or member is None:
    raise CashAccountRpcError("BANK_CALLBACK_ACTOR_DENIED", "42501")
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  found = (await session.execute(text("SELECT * FROM bank_connections WHERE company_id = :c AND id = :id"), {"c": c, "id": cid})).mappings().first()
  if found is None:
    raise CashAccountRpcError("BANK_CONNECTION_NOT_FOUND", "P0002")
  connection = dict(found)
  if (
    str(connection["user_id"]) != str(user_id)
    or connection["oauth_state"] != oauth_state
    or connection["status"] not in ("pending", "expired", "error")
    or connection["superseded_by"] is not None
    or expected_token != await bank_configuration_token(session, c)
  ):
    raise CashAccountRpcError("BANK_CALLBACK_CHANGED", "PT409")

  prior_raw = connection["accounts_data"] if connection["accounts_data"] is not None else []
  if isinstance(prior_raw, str):
    prior_raw = json.loads(prior_raw)
  priors = prior_raw if isinstance(prior_raw, list) else None
  new_uids = {jtext(a.get("uid")) for a in accounts}
  if (
    priors is None
    or any(not isinstance(a, dict) or not jtext(a.get("uid")) or not re.fullmatch(r"[A-Z]{3}", upper_or_none(a.get("currency")) or "") for a in priors)
    or len({jtext(a.get("uid")) for a in priors}) != len(priors)
    or any(key not in new_uids for key in no_iban_pairs)
  ):
    raise CashAccountRpcError("BANK_CALLBACK_PRIOR_INVALID", "PT409")

  # The token excludes sync observations. Carry those from the CURRENT prior account using UID plus identity, then
  # unique IBAN/currency, or the existing unambiguous no-IBAN pairing.
  next_accounts: list[dict[str, Any]] = []
  preserve: list[str] = []
  for account in accounts:
    uid = jtext(account.get("uid"))
    iban = niban(account.get("iban"))
    currency = jtext(account.get("currency"))
    prior = next(
      (
        a
        for a in priors
        if jtext(a.get("uid")) == uid
        and upper_or_none(a.get("currency")) == currency
        and (iban is None or niban(a.get("iban")) is None or niban(a.get("iban")) == iban)
      ),
      None,
    )
    if prior is None and iban is not None:
      same = [a for a in priors if upper_or_none(a.get("currency")) == currency and niban(a.get("iban")) == iban]
      if len(same) > 1:
        raise CashAccountRpcError("BANK_CALLBACK_IDENTITY_AMBIGUOUS", "PT409")
      prior = same[0] if same else None
    if prior is None and uid in no_iban_pairs:
      paired_uid = jtext(no_iban_pairs.get(uid))
      prior = next((a for a in priors if jtext(a.get("uid")) == paired_uid), None)
      unmatched_prior = [
        a
        for a in priors
        if upper_or_none(a.get("currency")) == currency
        and not any(
          jtext(n.get("uid")) == jtext(a.get("uid"))
          or (niban(n.get("iban")) is not None and niban(n.get("iban")) == niban(a.get("iban")) and upper_or_none(n.get("currency")) == currency)
          for n in accounts
        )
      ]
      unmatched_new = [
        n
        for n in accounts
        if upper_or_none(n.get("currency")) == currency
        and not any(
          jtext(a.get("uid")) == jtext(n.get("uid"))
          or (niban(n.get("iban")) is not None and niban(n.get("iban")) == niban(a.get("iban")) and upper_or_none(a.get("currency")) == currency)
          for a in priors
        )
      ]
      if (
        iban is not None
        or prior is None
        or upper_or_none(prior.get("currency")) != currency
        or nospace(prior.get("iban")) is not None
        or sum(1 for v in no_iban_pairs.values() if jtext(v) == jtext(prior.get("uid"))) != 1
        or len(unmatched_prior) != 1
        or len(unmatched_new) != 1
      ):
        raise CashAccountRpcError("BANK_CALLBACK_PAIRING_CHANGED", "PT409")
    if prior is None and any(jtext(a.get("uid")) == uid for a in priors):
      raise CashAccountRpcError("BANK_CALLBACK_IDENTITY_CHANGED", "PT409")
    merged = {k: v for k, v in account.items() if k not in _OBSERVATIONS and k != "ledger_account"}
    if prior is not None:
      merged.update({k: v for k, v in prior.items() if k in _OBSERVATIONS})
      enabled = jbool(prior.get("enabled"))
      merged["enabled"] = True if enabled is None else enabled
      merged["dedup_scope"] = (jtext(prior.get("dedup_scope")) or None) or niban(prior.get("iban")) or jtext(prior.get("uid"))
      if iban is None and jtext(prior.get("iban")):
        merged["iban"] = jtext(prior.get("iban"))
      if jtext(prior.get("dedup_scope")):
        preserve.append(uid or "")
    mirror = next((m for m in mirrors if jtext(m.get("uid")) == uid), None)
    if mirror is not None:
      merged["ledger_account"] = jtext(mirror.get("ledger_account"))
    next_accounts.append(merged)
  if any(a.get("enabled") is True and jtext(a.get("uid")) not in mirror_uids for a in next_accounts):
    raise CashAccountRpcError("BANK_CALLBACK_MIRROR_MISSING", "PT409")

  mirror_ledgers = {jtext(m.get("ledger_account")) for m in mirrors}
  for chart in chart_accounts:
    number = chart.get("account_number") if isinstance(chart, dict) else None
    if (
      number is None
      or not re.fullmatch(r"19[0-9]{2}", str(number))
      or chart.get("account_class") != 1
      or chart.get("account_type") != "asset"
      or chart.get("normal_balance") != "debit"
      or number not in mirror_ledgers
    ):
      raise CashAccountRpcError("BANK_CALLBACK_CHART_INVALID", "22023")
    await session.execute(
      text("""INSERT INTO chart_of_accounts(company_id, user_id, account_number, account_name, account_class, account_group,
                account_type, normal_balance, sru_code, k2_excluded, plan_type, is_active, is_system_account, description, sort_order)
              VALUES (:c, :u, :n, :name, 1, :grp, 'asset', 'debit', :sru, coalesce(:k2, false), 'full_bas', true, false, :descr, :sort)
              ON CONFLICT (company_id, account_number) DO NOTHING"""),
      {
        "c": c,
        "u": user_id,
        "n": number,
        "name": chart.get("account_name"),
        "grp": chart.get("account_group"),
        "sru": chart.get("sru_code"),
        "k2": chart.get("k2_excluded"),
        "descr": chart.get("description"),
        "sort": chart.get("sort_order"),
      },
    )
  if mirror_ledgers:
    present = {
      r[0]
      for r in (
        await session.execute(
          text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:n)"), {"c": c, "n": sorted(mirror_ledgers)}
        )
      ).all()
    }
    if any(ledger not in present for ledger in mirror_ledgers):
      raise CashAccountRpcError("BANK_CALLBACK_CHART_ACCOUNT_MISSING", "23514")

  await session.execute(
    text("""UPDATE bank_connections SET session_id = :s, status = 'pending_selection', accounts_data = CAST(:next AS jsonb),
              consent_expires = CAST(CAST(:exp AS text) AS timestamptz), oauth_state = NULL, error_message = NULL
             WHERE company_id = :c AND id = :id"""),
    {"s": session_id, "next": json.dumps(next_accounts), "exp": consent_expires, "c": c, "id": cid},
  )
  superseded = await supersession.supersede_bank_connections(session, c, user_id, cid, await bank_configuration_token(session, c), session_id, preserve)
  next_accounts = superseded["accounts"]

  # Refuse an automatic takeover of a claim the supersession did not release; clear validated own reuse UIDs together
  # so permutations do not collide halfway through promotion.
  reuse_ids = [jtext(m.get("reuse_cash_account_id")) for m in mirrors if jtext(m.get("reuse_cash_account_id"))]
  if reuse_ids:
    claimed = (
      await session.execute(
        text("""SELECT 1 FROM cash_accounts c LEFT JOIN bank_connections b ON b.id = c.bank_connection_id
                 WHERE c.id = ANY(CAST(:ids AS uuid[]))
                   AND (c.company_id <> :c OR (c.bank_connection_id <> :id AND b.status <> 'revoked'))"""),
        {"ids": reuse_ids, "c": c, "id": cid},
      )
    ).first()
    if claimed is not None:
      raise CashAccountRpcError("BANK_CALLBACK_MIRROR_CLAIMED", "PT409")
    await session.execute(
      text("UPDATE cash_accounts SET external_uid = NULL WHERE company_id = :c AND bank_connection_id = :id AND id = ANY(CAST(:ids AS uuid[]))"),
      {"c": c, "id": cid, "ids": reuse_ids},
    )
  for mirror in mirrors:
    account = next((a for a in next_accounts if isinstance(a, dict) and jtext(a.get("uid")) == jtext(mirror.get("uid"))), None) or {}
    await promote_psd2_cash_account(
      session,
      c,
      {
        **account,
        "bank_connection_id": cid,
        "external_uid": jtext(account.get("uid")),
        "reuse_cash_account_id": mirror.get("reuse_cash_account_id"),
        "expected_session_id": session_id,
      },
    )
  # Every account the new consent lists was re-keyed above. A row still bound here under any other uid is an account the
  # consent left out: release it as disconnect_bank_connection does, keeping the row and all its history.
  await session.execute(
    text("""UPDATE cash_accounts c SET bank_connection_id = NULL, external_uid = NULL
             WHERE c.company_id = :c AND c.bank_connection_id = :id
               AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(CAST(:accounts AS jsonb)) a WHERE a->>'uid' = c.external_uid)"""),
    {"c": c, "id": cid, "accounts": json.dumps(accounts)},
  )
  stored = (await session.execute(text("SELECT accounts_data FROM bank_connections WHERE company_id = :c AND id = :id"), {"c": c, "id": cid})).scalar_one()
  return {
    "connection": {"id": cid, "company_id": c, "user_id": str(user_id), "bank_name": connection["bank_name"]},
    "old_session_id": connection["session_id"],
    "accounts": as_array(stored),
    "superseded": superseded["superseded"],
  }


async def finalize_bank_callback(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Commit consent, supersession and all intended mirrors in one transaction (a savepoint here: a refusal rolls
  every write of the attempt back). `input_`: {companyId, userId, connectionId, oauthState, expectedToken,
  sessionId, consentExpires, accounts, mirrors, noIbanPairs}."""
  accounts = input_["accounts"]

  def currency_of(uid: str) -> str:
    account = next((a for a in accounts if a.get("uid") == uid), None)
    if account is None:
      raise RuntimeError("Bank callback mirror account missing")
    return account["currency"]

  chart_accounts = build_bank_chart_accounts(
    input_["companyId"], input_["userId"], [{"currency": currency_of(m["uid"]), "ledger_account": m["ledger_account"]} for m in input_["mirrors"]]
  )
  async with session.begin_nested():
    data = await finalize_bank_callback_rpc(
      session,
      input_["companyId"],
      input_["userId"],
      input_["connectionId"],
      input_["oauthState"],
      input_["expectedToken"],
      input_["sessionId"],
      input_.get("consentExpires"),
      json.loads(json.dumps(accounts)),
      json.loads(json.dumps(input_["mirrors"])),
      json.loads(json.dumps(chart_accounts, default=str)),
      dict(input_.get("noIbanPairs") or {}),
    )
  data = data or {}
  connection = data.get("connection") or {}
  # An absent key is `undefined` to the TS, which is neither null nor a string: refused like a wrong type.
  if (
    connection.get("id") != str(input_["connectionId"])
    or connection.get("company_id") != str(input_["companyId"])
    or connection.get("user_id") != str(input_["userId"])
    or not isinstance(data.get("accounts"), list)
    or not isinstance(data.get("superseded"), list)
    or "old_session_id" not in data
    or (data["old_session_id"] is not None and not isinstance(data["old_session_id"], str))
    or any(
      not isinstance(row, dict)
      or not isinstance(row.get("id"), str)
      or "session_id" not in row
      or (row["session_id"] is not None and not isinstance(row["session_id"], str))
      for row in data["superseded"]
    )
  ):
    raise RuntimeError("Bank callback receipt missing")
  return data


# ── Account selection, disconnect and session attachment (ported early by banking.api.03) ─────────────────────────

_LEDGER_RE = re.compile(r"19[0-9]{2}")
_SELECTION_STRIPPED_ON_ENABLE = ("claimed_by_company_id", "claimed_by_company_name", "deselected_elsewhere", "mirror_card_account")


def _nonempty(value: Any) -> str | None:
  """nullif(x->>'k', '')."""
  text_ = jtext(value)
  return text_ or None


def _selection_invalid(s: Any, selections: list[Any], accounts: list[Any] | None) -> bool:
  """One element of the RPC's BANK_SELECTION_INVALID EXISTS."""
  if not isinstance(s, dict):
    return True
  uid = _nonempty(s.get("uid"))
  if uid is None or not isinstance(s.get("enabled"), bool):
    return True
  if sum(1 for x in selections if isinstance(x, dict) and jtext(x.get("uid")) == uid) != 1:
    return True
  if sum(1 for x in accounts or [] if isinstance(x, dict) and jtext(x.get("uid")) == uid) != 1:
    return True
  if "ledger_account" in s and s["ledger_account"] is not None and not _LEDGER_RE.fullmatch(jtext(s["ledger_account"]) or ""):
    return True
  return bool(s["enabled"] and _nonempty(s.get("ledger_account")) is None)


async def _initial_sync_invalid(session: AsyncSession, initial_sync: Any) -> bool:
  """The RPC's check of p_initial_sync: an integer lookback of 1-365 days and a real date not in the future."""
  if not isinstance(initial_sync, dict):
    return True
  days, requested_from = initial_sync.get("lookback_days"), initial_sync.get("requested_from")
  if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
    return True
  if not isinstance(requested_from, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", requested_from):
    return True
  return bool((await session.execute(text("SELECT CAST(CAST(:d AS text) AS date) > current_date"), {"d": requested_from})).scalar_one())


async def save_bank_account_selection_rpc(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str | None,
  connection_id: UUID | str,
  expected_token: str | None,
  selections: Any,
  chart_accounts: Any = (),
  initial_sync: Any = None,
) -> dict[str, Any]:
  """The save_bank_account_selection RPC (db_objects: banking, python_service): under the company's cash-account lock,
  check the actor, the configuration token and the selection, then write the chart rows, delete the rows of accounts
  that yield their ledger, move this connection's rows to their new ledgers (chains and swaps included), release
  claims the selection takes over, store the selection and promote every mirrored account. `initial_sync`
  ({requested_from, lookback_days}) is the first import's window, stored with the activation while the first import is
  still owed. Returns `{status, accounts, mirrors, yielded}`."""
  c, cid = str(company_id), str(connection_id)
  chart_accounts = list(chart_accounts) if isinstance(chart_accounts, tuple) else chart_accounts
  if not isinstance(selections, list) or not isinstance(chart_accounts, list):
    raise CashAccountRpcError("BANK_SELECTION_INVALID", "22023")
  if initial_sync is not None and await _initial_sync_invalid(session, initial_sync):
    raise CashAccountRpcError("BANK_SELECTION_INVALID", "22023")
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
  actor = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none()
  member = None
  if user_id is not None:
    member = (
      await session.execute(
        text("SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u AND role IN ('owner','admin','member')"), {"c": c, "u": str(user_id)}
      )
    ).first()
  if user_id is None or (actor is not None and str(actor) != str(user_id)) or member is None:
    raise CashAccountRpcError("BANK_SELECTION_ACTOR_DENIED", "42501")
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  found = (await session.execute(text("SELECT * FROM bank_connections WHERE company_id = :c AND id = :id"), {"c": c, "id": cid})).mappings().first()
  if found is None:
    raise CashAccountRpcError("BANK_CONNECTION_NOT_FOUND", "P0002")
  connection = dict(found)
  if (
    expected_token != await bank_configuration_token(session, c)
    or connection["status"] not in ("active", "pending_selection")
    or connection["session_id"] is None
    or connection["superseded_by"] is not None
  ):
    raise CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409")

  raw_accounts = connection["accounts_data"]
  if isinstance(raw_accounts, str):
    raw_accounts = json.loads(raw_accounts)
  accounts: list[Any] | None = raw_accounts if isinstance(raw_accounts, list) else None
  # `jsonb_array_length(p) <> jsonb_array_length(NULL)` is NULL: a NULL accounts_data only fails through the EXISTS.
  if (accounts is not None and len(selections) != len(accounts)) or any(_selection_invalid(s, selections, accounts) for s in selections):
    raise CashAccountRpcError("BANK_SELECTION_INVALID", "22023")
  enabled_count = sum(1 for s in selections if s["enabled"])
  ledgers = [_nonempty(s.get("ledger_account")) for s in selections]
  named = [ledger for ledger in ledgers if ledger is not None]
  if enabled_count < 1 or enabled_count > 50 or len(named) != len(set(named)):
    raise CashAccountRpcError("BANK_SELECTION_LEDGER_CONFLICT", "23514")

  # Only selection fields come from the caller. Current provider identity, balance, cursor, dedup scope and accepted
  # history stay authoritative.
  by_uid = {jtext(s["uid"]): s for s in selections}
  next_accounts: list[dict[str, Any]] = []
  for account in accounts or []:
    selection = by_uid[jtext(account.get("uid"))]
    entry = {k: v for k, v in account.items() if k != "ledger_account"}
    entry["enabled"] = selection["enabled"]
    ledger = _nonempty(selection.get("ledger_account"))
    if ledger is not None:
      entry["ledger_account"] = ledger
    if selection["enabled"]:
      entry = {k: v for k, v in entry.items() if k not in _SELECTION_STRIPPED_ON_ENABLE}
    next_accounts.append(entry)

  # Newly allocated chart rows are part of this transaction too. Existing chart names and metadata are preserved;
  # unused injected rows are refused.
  for chart in chart_accounts:
    number = chart.get("account_number") if isinstance(chart, dict) else None
    if (
      number is None
      or not _LEDGER_RE.fullmatch(str(number))
      or chart.get("account_class") != 1
      or chart.get("account_type") != "asset"
      or chart.get("normal_balance") != "debit"
      or str(number) not in named
    ):
      raise CashAccountRpcError("BANK_SELECTION_CHART_INVALID", "22023")
    await session.execute(
      text("""INSERT INTO chart_of_accounts(company_id, user_id, account_number, account_name, account_class, account_group,
                account_type, normal_balance, sru_code, k2_excluded, plan_type, is_active, is_system_account, description, sort_order)
              VALUES (:c, :u, :n, :name, 1, :grp, 'asset', 'debit', :sru, coalesce(:k2, false), 'full_bas', true, false, :descr, :sort)
              ON CONFLICT (company_id, account_number) DO NOTHING"""),
      {
        "c": c,
        "u": str(user_id),
        "n": str(number),
        "name": chart.get("account_name"),
        "grp": chart.get("account_group"),
        "sru": chart.get("sru_code"),
        "k2": chart.get("k2_excluded"),
        "descr": chart.get("description"),
        "sort": chart.get("sort_order"),
      },
    )
  if named:
    present = {
      r[0]
      for r in (
        await session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:n)"), {"c": c, "n": named})
      ).all()
    }
    if any(ledger not in present for ledger in named):
      raise CashAccountRpcError("BANK_SELECTION_CHART_ACCOUNT_MISSING", "23514")

  params = {"c": c, "id": cid, "sel": json.dumps(selections), "acc": json.dumps(accounts)}

  # An account that yields its ledger (unchecked in this save, or unchecked in another live connection) to a checked
  # account of another physical account gives up its row. Promotion cannot adopt that row, and detaching it would
  # leave the other account's IBAN on the ledger. An unchecked account that asks for a ledger of its own is not
  # yielding: the move step below relocates its row in place.
  yields = (
    (
      await session.execute(
        text(r"""
          SELECT c.* FROM public.cash_accounts c
          WHERE c.company_id = :c AND c.bank_connection_id IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM public.bank_connections b WHERE b.id = c.bank_connection_id AND b.status = 'revoked')
            AND ((c.bank_connection_id = CAST(:id AS uuid) AND EXISTS (SELECT 1 FROM jsonb_array_elements(CAST(:sel AS jsonb)) u
                  WHERE u->>'uid' = c.external_uid AND NOT (u->>'enabled')::boolean
                    AND nullif(u->>'ledger_account','') IS NULL))
              OR (c.bank_connection_id <> CAST(:id AS uuid) AND c.enabled = false))
            AND EXISTS (SELECT 1 FROM jsonb_array_elements(CAST(:sel AS jsonb)) s
              JOIN jsonb_array_elements(CAST(:acc AS jsonb)) a ON a->>'uid' = s->>'uid'
              WHERE (s->>'enabled')::boolean AND s->>'ledger_account' = c.ledger_account
                AND c.id IS DISTINCT FROM nullif(s->>'reuse_cash_account_id','')::uuid
                AND (c.currency <> upper(a->>'currency')
                  OR (nullif(upper(regexp_replace(c.iban, '\s', '', 'g')), '') IS NOT NULL
                    AND nullif(upper(regexp_replace(c.iban, '\s', '', 'g')), '')
                      IS DISTINCT FROM nullif(upper(regexp_replace(a->>'iban', '\s', '', 'g')), ''))))
          ORDER BY c.id
        """),
        params,
      )
    )
    .mappings()
    .all()
  )
  carry_primary: str | None = None
  yielded: list[dict[str, Any]] = []
  for row in yields:
    has_history = (
      await session.execute(text("SELECT 1 FROM transactions t WHERE t.company_id = :c AND t.cash_account_id = :y LIMIT 1"), {"c": c, "y": row["id"]})
    ).first() is not None
    if has_history or len(await cash_account_retirement_dependencies(session, c, row["id"]) or []) > 0:
      raise CashAccountRpcError("BANK_SELECTION_YIELD_HAS_HISTORY", "23514", await cash_account_refusal_detail(session, c, row["id"], row["ledger_account"]))
    if row["is_primary"]:
      carry_primary = row["ledger_account"]
    await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c AND id = :y"), {"c": c, "y": row["id"]})
    yielded.append(
      {"id": str(row["id"]), "ledger_account": row["ledger_account"], "bank_connection_id": str(row["bank_connection_id"]), "is_primary": row["is_primary"]}
    )

  # A cash account row is the bank account (connection + uid), not its BAS number. An account of this connection that
  # asks for another ledger keeps its row, transactions and primary flag; only ledger_account changes, once the wanted
  # ledger is free after every such move (chains and swaps). A ledger held by any row that stays put keeps the release
  # and promotion rules below.
  moves = (
    await session.execute(
      text("""SELECT c.id, s->>'ledger_account' AS ledger FROM public.cash_accounts c
               JOIN jsonb_array_elements(CAST(:sel AS jsonb)) s ON s->>'uid' = c.external_uid
              WHERE c.company_id = :c AND c.bank_connection_id = CAST(:id AS uuid)
                AND nullif(s->>'ledger_account','') IS NOT NULL AND s->>'ledger_account' <> c.ledger_account
                AND nullif(s->>'reuse_cash_account_id','') IS NULL
              ORDER BY c.id"""),
      params,
    )
  ).all()
  move_ids = [str(r[0]) for r in moves]
  move_ledgers = [r[1] for r in moves]

  async def holders(ledger: str) -> list[str]:
    return [
      str(r[0])
      for r in (await session.execute(text("SELECT id FROM cash_accounts WHERE company_id = :c AND ledger_account = :l"), {"c": c, "l": ledger})).all()
    ]

  while True:
    kept = [(i, ledger) for i, ledger in zip(move_ids, move_ledgers, strict=True) if all(h in move_ids for h in await holders(ledger))]
    if len(kept) == len(move_ids):
      break
    move_ids = [i for i, _ in kept]
    move_ledgers = [ledger for _, ledger in kept]
  # UNIQUE (company_id, ledger_account) is checked row by row, so a move runs once its ledger is free. Only a closed
  # cycle (a swap) blocks every move; one of its rows then waits on an unused 19xx number for a round.
  while move_ids:
    done: list[str] = []
    for i, ledger in zip(move_ids, move_ledgers, strict=True):
      if not await holders(ledger):
        done.append(i)
    # The CTE's UPDATE saw one snapshot: every ready row moves, none of them blocking another in the same round.
    ready = [(i, ledger) for i, ledger in zip(move_ids, move_ledgers, strict=True) if i in done]
    for i, ledger in ready:
      await session.execute(text("UPDATE cash_accounts SET ledger_account = :l WHERE company_id = :c AND id = :i"), {"l": ledger, "c": c, "i": i})
    if done:
      remaining = [(i, ledger) for i, ledger in zip(move_ids, move_ledgers, strict=True) if i not in done]
      move_ids = [i for i, _ in remaining]
      move_ledgers = [ledger for _, ledger in remaining]
    else:
      park = (
        await session.execute(
          text("""SELECT g::text FROM generate_series(1999, 1920, -1) g
                   WHERE NOT EXISTS (SELECT 1 FROM cash_accounts h WHERE h.company_id = :c AND h.ledger_account = g::text) LIMIT 1"""),
          {"c": c},
        )
      ).scalar_one_or_none()
      if park is None:
        raise CashAccountRpcError("BANK_SELECTION_LEDGER_CONFLICT", "23514")
      await session.execute(text("UPDATE cash_accounts SET ledger_account = :l WHERE company_id = :c AND id = :i"), {"l": park, "c": c, "i": move_ids[0]})

  # Derive releases under lock. A caller cannot ask to release an unrelated row or a live claim from another
  # connection. Physical identity is checked again by the shared promotion function before any final binding changes.
  await session.execute(
    text("""UPDATE public.cash_accounts c SET bank_connection_id = NULL, external_uid = NULL
             WHERE c.company_id = :c AND c.bank_connection_id IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM public.bank_connections b WHERE b.id = c.bank_connection_id AND b.status = 'revoked')
               AND EXISTS (SELECT 1 FROM jsonb_array_elements(CAST(:sel AS jsonb)) s
                 WHERE (s->>'enabled')::boolean AND s->>'ledger_account' = c.ledger_account
                   AND c.id IS DISTINCT FROM nullif(s->>'reuse_cash_account_id','')::uuid
                   AND ((c.bank_connection_id = CAST(:id AS uuid) AND c.external_uid IS DISTINCT FROM s->>'uid')
                     OR (c.bank_connection_id <> CAST(:id AS uuid) AND c.enabled = false)))"""),
    params,
  )
  await session.execute(
    text("""UPDATE bank_connections SET accounts_data = CAST(:next AS jsonb),
              status = CASE WHEN status = 'pending_selection' THEN 'active' ELSE status END,
              initial_sync_requested_from = CASE WHEN CAST(:days AS integer) IS NOT NULL AND status = 'pending_selection'
                  AND initial_sync_completed_at IS NULL
                THEN CAST(CAST(:from AS text) AS date) ELSE initial_sync_requested_from END,
              initial_sync_lookback_days = CASE WHEN CAST(:days AS integer) IS NOT NULL AND status = 'pending_selection'
                  AND initial_sync_completed_at IS NULL
                THEN CAST(:days AS integer) ELSE initial_sync_lookback_days END
             WHERE company_id = :c AND id = :id"""),
    {
      "next": json.dumps(next_accounts),
      "c": c,
      "id": cid,
      "days": initial_sync["lookback_days"] if initial_sync else None,
      "from": initial_sync["requested_from"] if initial_sync else None,
    },
  )

  mirrors: list[Any] = []
  stored_next = as_array((await session.execute(text("SELECT accounts_data FROM bank_connections WHERE id = :id"), {"id": cid})).scalar_one())
  for account in stored_next:
    if _nonempty(account.get("ledger_account")) is None:
      continue
    selection = by_uid[jtext(account.get("uid"))]
    mirrors.append(
      await promote_psd2_cash_account(
        session,
        c,
        {
          **account,
          "bank_connection_id": cid,
          "external_uid": jtext(account.get("uid")),
          "reuse_cash_account_id": selection.get("reuse_cash_account_id"),
          "expected_session_id": connection["session_id"],
          "user_chosen_ledger": True,
        },
      )
    )
  # A deleted yielding row's primary flag follows its ledger.
  if carry_primary is not None:
    heir = (
      await session.execute(text("SELECT id FROM cash_accounts WHERE company_id = :c AND ledger_account = :l"), {"c": c, "l": carry_primary})
    ).scalar_one_or_none()
    await set_cash_account_primary(session, c, heir)  # type: ignore[arg-type]
  final = (await session.execute(text("SELECT status, accounts_data FROM bank_connections WHERE company_id = :c AND id = :id"), {"c": c, "id": cid})).one()
  return {"status": final[0], "accounts": final[1], "mirrors": mirrors, "yielded": yielded}


class BankAccountsLimitError(Exception):
  """A refusal of the usage gate, with its registry code and the numbers it names."""

  def __init__(self, message: str, code: str, details: Any = None) -> None:
    super().__init__(message)
    self.code = code
    self.details = details


def selection_error(error: CashAccountRpcError) -> CashAccountRpcError:
  """The RPC raises its refusals by name under a generic SQLSTATE (23514, 23505, PT409). A registered name becomes the
  code so the route answers with that message instead of a generic validation or conflict error (`pg_code` keeps the
  SQLSTATE). A refusal about a bank account carries a DETAIL naming it, and then the answer is a sentence naming that
  account and what to do (api.cash_accounts.selection_refusal)."""
  message = str(error)
  named = named_selection_refusal(message, parse_selection_refusal_detail(error.detail)) if has_error_entry(message) else None
  if named:
    refusal = CashAccountRpcError(named, message)
    refusal.pg_code = error.code  # type: ignore[attr-defined]
    return user_facing(refusal, message)
  out = CashAccountRpcError(message, message if has_error_entry(message) else error.code)
  out.pg_code = error.code  # type: ignore[attr-defined]
  return out


async def _refuse_accounts_above_included(
  session: AsyncSession, company_id: UUID | str, connection_id: UUID | str, selections: Sequence[Mapping[str, Any]]
) -> None:
  """refuseAccountsAboveIncluded: the stop at the live bank accounts the plan includes (api.billing), before the
  selection is saved: the connection's accounts with the selection's choices applied (an account switched on is taken
  over here, so another company's claim no longer counts) against the company's other live accounts. A refusal is a
  sentence the picker shows. Only while bank accounts are billed (FORTKNOX_USAGE_BILLING_KINDS)."""
  if "bank_account" not in billing_service.billed_usage_kinds():
    return
  stored = (
    await session.execute(
      text("SELECT accounts_data FROM bank_connections WHERE id = :id AND company_id = :c"), {"id": str(connection_id), "c": str(company_id)}
    )
  ).scalar_one_or_none()
  chosen = {s["uid"]: s["enabled"] for s in selections}
  accounts: list[Mapping[str, Any]] = []
  for account in stored if isinstance(stored, list) else []:
    enabled = chosen.get(account.get("uid"))
    if enabled is None:
      enabled = account.get("enabled") is True
    accounts.append({**account, "enabled": enabled, "claimed_by_company_id": None if enabled else account.get("claimed_by_company_id")})
  refusal = await billing_service.bank_accounts_selection_refusal(session, company_id, connection_id, accounts)
  if refusal:
    raise user_facing(BankAccountsLimitError(refusal.get("messageSv") or "", refusal["code"], refusal.get("details")), refusal["code"])


async def save_bank_account_selection(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  connection_id: UUID | str,
  expected_token: str,
  selections: Sequence[Mapping[str, Any]],
  initial_sync: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """saveBankAccountSelection: the caller prepares a selection (`[{uid, enabled, currency, ledger_account?,
  reuse_cash_account_id}]`) without writing chart, route or cash rows; this commits it in one transaction (a savepoint
  here: a refusal rolls every write back). `initial_sync` ({requestedFrom, lookbackDays}) is the first import's window the
  user picked, saved on activation so the cron takes it when the inline import is deferred or fails. Returns `{status,
  accounts, yielded}` (and the RPC's mirrors)."""
  await _refuse_accounts_above_included(session, company_id, connection_id, selections)
  chart_accounts = build_bank_chart_accounts(company_id, user_id, selections)
  try:
    async with session.begin_nested():
      data = await save_bank_account_selection_rpc(
        session,
        company_id,
        user_id,
        connection_id,
        expected_token,
        json.loads(json.dumps(list(selections))),
        json.loads(json.dumps(chart_accounts, default=str)),
        {"requested_from": initial_sync["requestedFrom"], "lookback_days": initial_sync["lookbackDays"]} if initial_sync else None,
      )
  except CashAccountRpcError as e:
    raise selection_error(e) from e
  if not data or not data.get("status") or not isinstance(data.get("accounts"), list):
    raise RuntimeError("Bank selection receipt missing")
  return data


async def disconnect_bank_connection(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, connection_id: UUID | str, expected_token: str
) -> dict[str, Any]:
  """disconnectBankConnection: release the provider route without changing cash IDs or historical links (the
  disconnect_bank_connection RPC, owned by mcp), and check its receipt `{connection_id, session_id, bank_name,
  released_cash_accounts}`."""
  from api.mcp import service as mcp_service

  async with session.begin_nested():
    data = await mcp_service.disconnect_bank_connection(session, str(company_id), str(user_id), str(connection_id), expected_token)
  if (
    not isinstance(data, dict)
    or data.get("connection_id") != str(connection_id)
    or (data.get("session_id") is not None and not isinstance(data.get("session_id"), str))
    or (data.get("bank_name") is not None and not isinstance(data.get("bank_name"), str))
    or not (isinstance(data.get("released_cash_accounts"), int) and not isinstance(data.get("released_cash_accounts"), bool))
  ):
    raise RuntimeError("Bank disconnect receipt missing")
  return data


async def attach_shared_bank_session(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, source_connection_id: UUID | str) -> dict[str, Any]:
  """attachSharedBankSession: re-evaluate reusable consent and account claims inside the insertion (the
  attach_shared_bank_session RPC, api.auth.bank_session_attach), and check its receipt `{connection_id,
  account_count, bank_name, consent_expires}` (consent_expires as PostgREST's JSON carried the timestamptz)."""
  from api.auth.bank_session_attach import BankSessionAttachError
  from api.auth.bank_session_attach import attach_shared_bank_session as attach_rpc

  try:
    async with session.begin_nested():
      data: Any = await attach_rpc(session, UUID(str(company_id)), UUID(str(user_id)), UUID(str(source_connection_id)))
  except BankSessionAttachError as e:
    raise CashAccountRpcError(str(e), e.sqlstate) from e
  if isinstance(data, dict):
    data = dict(data)
    expires = data.get("consent_expires")
    if isinstance(expires, datetime):
      data["consent_expires"] = postgres_json_timestamptz(expires)
    if isinstance(data.get("connection_id"), UUID):
      data["connection_id"] = str(data["connection_id"])
  count = data.get("account_count") if isinstance(data, dict) else None
  if (
    not isinstance(data, dict)
    or not isinstance(data.get("connection_id"), str)
    or not isinstance(count, int)
    or isinstance(count, bool)
    or count < 1
    or (data.get("bank_name") is not None and not isinstance(data.get("bank_name"), str))
    or (data.get("consent_expires") is not None and not isinstance(data.get("consent_expires"), str))
  ):
    raise RuntimeError("Bank session attachment receipt missing")
  return data
