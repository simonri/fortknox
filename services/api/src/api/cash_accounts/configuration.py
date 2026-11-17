"""Bank configuration transactions (port of src/lib/cash-accounts/configuration.ts, in part: readBankConfiguration,
readBankCallbackConfiguration, finalizeBankCallback and buildBankChartAccounts, with the read_bank_configuration,
bank_configuration_token, read_bank_callback_configuration and finalize_bank_callback RPCs (db_objects: banking,
python_service); ported early by banking.api.01 for the Enable Banking callback). saveBankAccountSelection,
disconnectBankConnection and attachSharedBankSession stay with banking.api.06.

The token is a fingerprint of the company's whole bank configuration (connections, cash rows, posted 19xx ledgers):
a write that read it earlier refuses with PT409 when anything changed in between.
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.ledger_slots import bank_ledger_name
from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.psd2 import as_array, jbool, jtext, niban, nospace, promote_psd2_cash_account, upper_or_none
from api.open_banking import supersede
from api.sie import service as sie_service

_OBSERVATIONS = ("balance", "available_balance", "balance_updated_at", "accepted_history_days")

_TOKEN_SQL = """
  SELECT encode(extensions.digest(jsonb_build_object('version', 1, 'company', CAST(:c AS uuid),
    'connections', (SELECT coalesce(jsonb_agg(public.bank_connection_configuration_state(to_jsonb(b)) ORDER BY b.id), '[]')
      FROM public.bank_connections b WHERE b.company_id = :c),
    'cash', (SELECT coalesce(jsonb_agg(to_jsonb(c) - ARRAY['balance','available_balance','balance_updated_at','updated_at'] ORDER BY c.id), '[]')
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
  """The read_bank_configuration RPC: `{token, connection: {id, status, accounts_data, session_id, bank_name}}`."""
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
    },
  }


async def read_bank_configuration(session: AsyncSession, company_id: UUID | str, connection_id: UUID | str) -> dict[str, Any]:
  data = await read_bank_configuration_rpc(session, company_id, connection_id)
  if not data.get("token") or not data.get("connection"):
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
  accounts = data["connection"]["accounts_data"]
  if not data.get("token") or data["connection"].get("id") != str(connection_id) or (accounts is not None and not isinstance(accounts, list)):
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


def _accounts_valid(accounts: Any) -> bool:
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
    or not _accounts_valid(accounts)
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
  superseded = await supersede.supersede_bank_connections(session, c, user_id, cid, await bank_configuration_token(session, c), session_id, preserve)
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
  connection = data.get("connection") or {}
  if (
    connection.get("id") != str(input_["connectionId"])
    or connection.get("company_id") != str(input_["companyId"])
    or connection.get("user_id") != str(input_["userId"])
    or not isinstance(data.get("accounts"), list)
    or not isinstance(data.get("superseded"), list)
    or (data.get("old_session_id") is not None and not isinstance(data.get("old_session_id"), str))
    or any(
      not isinstance(row.get("id"), str) or (row.get("session_id") is not None and not isinstance(row.get("session_id"), str)) for row in data["superseded"]
    )
  ):
    raise RuntimeError("Bank callback receipt missing")
  return data
