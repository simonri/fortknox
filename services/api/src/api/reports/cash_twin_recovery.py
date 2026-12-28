"""The merges of twin cash accounts that recorded their start but never their completion, held against the current rows (ports of
the inspect_historical_cash_twin_repair and report_historical_cash_twin_repairs RPCs; called by src/lib/cash-accounts/heal-twins.ts).
Read only: the answer is what the rows say today, never a proof of what was once committed."""

import json
import re
from collections import Counter
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.manage import RETIREMENT_DEPENDENCIES_SQL, CashAccountRpcError
from api.cash_accounts.psd2 import jbool, jtext, niban

__all__ = ["inspect_historical_cash_twin_repair", "report_historical_cash_twin_repairs"]

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_LEDGER = re.compile(r"[0-9]{4}")
_COUNT = re.compile(r"[0-9]{1,10}")
_OUTCOMES = ("rekeyed-into-keeper", "deleted", "demoted-to-manual", "kept-manual")
_LIMITATIONS = (
  "current-state-only",
  "original-provider-identity-not-recorded",
  "original-transaction-ids-and-bindings-not-recorded",
  "original-primary-state-not-recorded",
  "original-journal-and-dependency-state-not-recorded",
  "no-historical-completion-time-inferred",
)


def _utc(expression: str) -> str:
  """A timestamptz as jsonb prints it in UTC."""
  return f"(to_jsonb(({expression}) AT TIME ZONE 'UTC') #>> '{{}}') || '+00:00'"


_STARTED = text(f"""
  SELECT s.payload::text AS payload, {_utc("s.occurred_at")} AS started_at, {_utc("statement_timestamp()")} AS observed_at,
    (SELECT coalesce(jsonb_agg(jsonb_build_object('eventId', p.event_id, 'recordedAt', {_utc("p.occurred_at")}) ORDER BY p.occurred_at, p.event_id), '[]')
     FROM processing_history p
     WHERE p.company_id = s.company_id AND p.event_type = s.event_type AND p.causation_id = s.event_id AND p.payload->>'phase' = 'completed'
    )::text AS completions
  FROM processing_history s
  WHERE s.company_id = :c AND s.event_id = :event AND s.event_type = 'CashAccountTwinsMerged' AND s.payload->>'phase' = 'started'
""")

# Everything the verdict is reached on, in one statement: one snapshot, as the STABLE function had.
_CURRENT = text(f"""
  SELECT jsonb_build_object(
    'keeper', (SELECT to_jsonb(k) FROM cash_accounts k WHERE k.company_id = :c AND k.id = :keeper),
    'live', (SELECT to_jsonb(l) FROM cash_accounts l WHERE l.company_id = :c AND l.id = :live),
    'connection', (SELECT to_jsonb(b) FROM bank_connections b WHERE b.company_id = :c AND b.id = :connection),
    'retired', (SELECT coalesce(jsonb_object_agg(r.id, jsonb_build_object(
        'row', (SELECT to_jsonb(c) FROM cash_accounts c WHERE c.company_id = :c AND c.id = r.id),
        'dependencies', (SELECT to_jsonb({RETIREMENT_DEPENDENCIES_SQL}) FROM cash_accounts c WHERE c.company_id = :c AND c.id = r.id),
        'total', t.total,
        'movable', t.movable)), '{{}}')
      FROM unnest(CAST(:retired AS uuid[])) r(id)
      CROSS JOIN LATERAL (
        SELECT count(*) AS total, count(*) FILTER (WHERE cash_transaction_is_movable(:c, t.id)) AS movable
        FROM transactions t WHERE t.company_id = :c AND t.cash_account_id = r.id
      ) t)
  )::text
""")

_UNFINISHED = text("""
  SELECT s.company_id, s.event_id FROM processing_history s
  WHERE s.event_type = 'CashAccountTwinsMerged' AND s.payload->>'phase' = 'started'
    AND (CAST(:c AS uuid) IS NULL OR s.company_id = CAST(:c AS uuid))
    AND NOT EXISTS (
      SELECT 1 FROM processing_history p
      WHERE p.company_id = s.company_id AND p.event_type = s.event_type AND p.causation_id = s.event_id AND p.payload->>'phase' = 'completed')
  ORDER BY s.occurred_at, s.event_id
""")


def _field(value: Any, key: str) -> str | None:
  """jsonb `->>`: None for anything but an object."""
  return jtext(value.get(key)) if isinstance(value, Mapping) else None


def _is(pattern: re.Pattern[str], value: str | None) -> bool:
  return value is not None and pattern.fullmatch(value) is not None


def _ledger(value: str | None) -> str | None:
  """A ledger account, or None for a value that is none: nothing else a row holds is repeated in the report."""
  return value if _is(_LEDGER, value) else None


def _readable_start(payload: Mapping[str, Any]) -> bool:
  keeper, before = payload.get("keeper"), _field(payload, "sync_ledger_before")
  return (
    isinstance(keeper, Mapping)
    and _is(_UUID, _field(keeper, "id"))
    and _is(_LEDGER, _field(keeper, "ledger_account"))
    and _is(_UUID, _field(payload, "live_row_id"))
    and _is(_UUID, _field(payload, "bank_connection_id"))
    and _field(payload, "sync_ledger_after") == _field(keeper, "ledger_account")
    and (before is None or _is(_LEDGER, before))
    and isinstance(payload.get("retired"), list)
  )


def _readable_retirement(payload: Mapping[str, Any]) -> bool:
  keeper_id, live_id, retired = _field(payload["keeper"], "id"), _field(payload, "live_row_id"), payload["retired"]

  def is_count(row: Mapping[str, Any], key: str) -> bool:
    return not isinstance(row.get(key), str) and _is(_COUNT, _field(row, key))

  readable = all(
    isinstance(row, Mapping)
    and _is(_UUID, _field(row, "id"))
    and _is(_LEDGER, _field(row, "ledger_account"))
    and _field(row, "id") != keeper_id
    and is_count(row, "movable")
    and is_count(row, "staying")
    and _field(row, "outcome") in _OUTCOMES
    for row in retired
  )
  ids = Counter(_field(row, "id") for row in retired)
  return readable and all(count == 1 for count in ids.values()) and (live_id == keeper_id or live_id in ids)


class _Findings:
  def __init__(self) -> None:
    self.issues: list[dict[str, Any]] = []
    self._verdicts: set[str] = set()

  def add(self, verdict: str, kind: str, about: str | None) -> None:
    self._verdicts.add(verdict)
    self.issues.append({"kind": kind, "id": about})

  @property
  def classification(self) -> str:
    return next((v for v in ("contradictory", "insufficient-evidence", "partial") if v in self._verdicts), "consistent-with-completion")


async def inspect_historical_cash_twin_repair(session: AsyncSession, company_id: UUID, started_event_id: UUID) -> dict[str, Any]:
  """One started event against the current rows: 'partial', 'consistent-with-completion', 'contradictory' or
  'insufficient-evidence', with the issues, the limitations and redacted facts of the retired rows."""
  started = (await session.execute(_STARTED, {"c": company_id, "event": started_event_id})).mappings().first()
  if started is None:
    raise CashAccountRpcError("CASH_ACCOUNT_STARTED_EVENT_NOT_FOUND", "P0002")
  payload = json.loads(started["payload"])
  report: dict[str, Any] = {
    "companyId": str(company_id),
    "startedEventId": str(started_event_id),
    "startedAt": started["started_at"],
    "observedAt": started["observed_at"],
    "completionRecords": json.loads(started["completions"]),
    "classification": "insufficient-evidence",
    "issues": [],
    "retired": [],
    "route": {},
    "limitations": list(_LIMITATIONS),
  }
  if not _readable_start(payload):
    return {**report, "issues": [{"kind": "malformed-started-payload"}]}
  if not _readable_retirement(payload):
    return {**report, "issues": [{"kind": "malformed-retirement-intent"}]}

  planned = sorted(payload["retired"], key=lambda row: row["id"].lower())
  ids = {"keeper": UUID(payload["keeper"]["id"]), "live": UUID(payload["live_row_id"]), "connection": UUID(payload["bank_connection_id"])}
  found = await session.execute(_CURRENT, {"c": company_id, **ids, "retired": [UUID(row["id"]) for row in planned]})
  current = json.loads(found.scalar_one())
  keeper = current["keeper"]
  if keeper is None:
    return {**report, "classification": "contradictory", "issues": [{"kind": "keeper-missing", "id": payload["keeper"]["id"]}]}

  findings = _Findings()
  expected_ledger = payload["keeper"]["ledger_account"]
  if keeper["ledger_account"] != expected_ledger:
    findings.add("contradictory", "keeper-ledger-changed", keeper["id"])
  if niban(keeper["iban"]) is None:
    findings.add("insufficient-evidence", "keeper-physical-identity-unavailable", keeper["id"])
  return {
    **report,
    "keeper": {
      "id": keeper["id"],
      "expectedLedger": expected_ledger,
      "currentLedger": _ledger(keeper["ledger_account"]),
      "isPrimary": keeper["is_primary"],
    },
    "route": _route(findings, payload, keeper, current["live"] or {}, current["connection"] or {}),
    "retired": [_retired(findings, row, current["retired"][str(UUID(row["id"]))], keeper) for row in planned],
    "issues": findings.issues,
    "classification": findings.classification,
  }


def _route(
  findings: _Findings, payload: Mapping[str, Any], keeper: Mapping[str, Any], live: Mapping[str, Any], connection: Mapping[str, Any]
) -> dict[str, Any]:
  """Where the bank connection sends the account today."""
  after = payload["sync_ledger_after"]
  route = {"connectionId": payload["bank_connection_id"], "status": connection.get("status"), "expectedLedger": after}
  if not connection or connection["status"] == "revoked" or connection["superseded_by"] is not None or connection["session_id"] is None:
    findings.add("insufficient-evidence", "original-connection-no-longer-available", payload["bank_connection_id"])
    return route
  connection_id, accounts = connection["id"], connection["accounts_data"]
  if not isinstance(accounts, list):
    findings.add("insufficient-evidence", "current-route-metadata-unavailable", connection_id)
    return route

  iban = niban(keeper["iban"])
  uid = next((row["external_uid"] for row in (keeper, live) if row.get("bank_connection_id") == connection_id), None)

  def is_the_account(account: Any) -> bool:
    if uid is not None:
      return _field(account, "uid") == uid
    return iban is not None and (_field(account, "currency") or "").upper() == keeper["currency"] and niban(_field(account, "iban")) == iban

  matching = [account for account in accounts if is_the_account(account)]
  if len(matching) != 1 or not _field(matching[0], "uid"):
    findings.add("insufficient-evidence", "current-route-identity-ambiguous", connection_id)
    return route
  (account,) = matching
  ledger, account_iban, currency = _field(account, "ledger_account"), niban(_field(account, "iban")), _field(account, "currency")
  owns = keeper["bank_connection_id"] == connection_id and keeper["external_uid"] == _field(account, "uid")

  if account_iban is None:
    findings.add("insufficient-evidence", "route-physical-identity-unavailable", connection_id)
  elif (currency.upper() if currency else currency) != keeper["currency"] or (iban is not None and account_iban != iban):
    findings.add("contradictory", "route-physical-identity-conflict", connection_id)
  if "enabled" in account and not isinstance(account["enabled"], bool):
    findings.add("insufficient-evidence", "route-selection-unavailable", connection_id)
  elif (jbool(account.get("enabled")) is not False) != keeper["enabled"]:
    findings.add("contradictory", "route-selection-conflict", keeper["id"])
  if ledger != after:
    if ledger == _field(payload, "sync_ledger_before"):
      findings.add("partial", "route-still-at-recorded-before-state", connection_id)
    else:
      findings.add("contradictory", "route-outside-recorded-intent", connection_id)
  if not owns:
    if keeper["bank_connection_id"] not in (None, connection_id):
      findings.add("insufficient-evidence", "keeper-now-on-another-connection", keeper["id"])
    else:
      findings.add("partial", "keeper-provider-handover-incomplete", keeper["id"])
  return {**route, "currentLedger": _ledger(ledger), "keeperOwnsUid": owns}


def _retired(findings: _Findings, planned: Mapping[str, Any], current: Mapping[str, Any], keeper: Mapping[str, Any]) -> dict[str, Any]:
  """One account the merge was to retire: what was planned for it and what it is today."""
  row, dependencies, movable = current["row"] or {}, current["dependencies"] or [], current["movable"]
  claimed = row.get("bank_connection_id") is not None or row.get("external_uid") is not None
  if not row:
    if planned["outcome"] in ("kept-manual", "demoted-to-manual") or planned["staying"] > 0:
      findings.add("contradictory", "retained-row-missing", planned["id"])
  else:
    iban = niban(keeper["iban"])
    if row["ledger_account"] != planned["ledger_account"] or row["currency"] != keeper["currency"] or (iban is not None and niban(row["iban"]) != iban):
      findings.add("contradictory", "retired-row-identity-conflict", row["id"])
    if planned["outcome"] == "deleted" or movable > 0 or claimed or row["is_primary"]:
      findings.add("partial", "retirement-incomplete", row["id"])
    if planned["outcome"] != "kept-manual" and dependencies:
      findings.add("partial", "retirement-needs-dependency-review", row["id"])
  return {
    "id": planned["id"],
    "expectedLedger": planned["ledger_account"],
    "plannedOutcome": planned["outcome"],
    "plannedMovable": planned["movable"],
    "plannedStaying": planned["staying"],
    "exists": bool(row),
    "currentLedger": _ledger(row.get("ledger_account")),
    "currentMovable": movable,
    "currentStaying": current["total"] - movable,
    "hasProviderClaim": claimed,
    "isPrimary": row.get("is_primary"),
    "dependencies": dependencies,
  }


async def report_historical_cash_twin_repairs(session: AsyncSession, company_id: UUID | None, started_event_id: UUID | None) -> list[dict[str, Any]]:
  """The inspection of every started event without its completion (of every company when `company_id` is None), or of the one
  event named, which needs its company."""
  if started_event_id is not None:
    if company_id is None:
      raise CashAccountRpcError("CASH_ACCOUNT_RECOVERY_COMPANY_REQUIRED", "22023")
    return [await inspect_historical_cash_twin_repair(session, company_id, started_event_id)]
  unfinished = (await session.execute(_UNFINISHED, {"c": company_id})).all()
  return [await inspect_historical_cash_twin_repair(session, company, event) for company, event in unfinished]
