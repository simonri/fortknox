"""What the bank feed service answers, and how a failure reads (the pure half of src/lib/bank-feed/service.ts; the calls are
bank_feed_service).

A connection row is a dict with PostgREST's values (api.bookkeeping.rows.pg_row): ISO strings, jsonb parsed. The attempt a row
keeps (bank_connections.consent_attempt) is a dict of:

  method, state ('pending' | 'failed' | 'partially_authorised'), sca_status, failure_code, started_at;
  listing_only           Svea: this consent only lists accounts;
  replace_connection_id  the Enable Banking row a switch hands over at account selection;
  extended_history_days;
  return_to              redirect: the entry point the browser comes back to, so a restart needs no body;
  listing_consent_id     Svea: the listing consent, ended once the second consent (naming the chosen accounts) is valid;
  renews_connection_id   a renewal: the Open Payments row whose consent this attempt's consent replaces, so a restart that
                         creates the consent anew names that consent again;
  co_signing             the consent is partly signed and a co-signer signs now: their own BankID, so the signing calls carry
                         their number, not the one the consent was created with. Cleared when a new consent is created;
  unended_consent_id     a removed connection only: its consent, which the bank did not end when the connection was removed.
                         Connect counts it against the company's one bank connection until it is ended, so the next attempt
                         ends it first, and the daily retry asks for a company that does not come back;
  selection              kept through finalize for the selection step: listing_only, replace_connection_id,
                         extended_history_days, method, return_to and Svea's chosen accounts [{uid, enabled, ledger_account}].
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from sqlalchemy.exc import DBAPIError

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.cash_accounts.ledger_slots import normalize_iban, physical_account_key
from api.common.dates import end_of_day_iso_stockholm
from api.common.structured_errors import has_error_entry
from api.common.user_facing import user_facing_code
from api.common.zod import js_trim
from api.invoices.service import OperationOutcome
from api.transactions.bank_feed_errors import BANK_FEED_NOT_FOUND, BankFeedError, ConsentOverError
from api.transactions.bank_feed_failure_text import OPEN_BANKING_FAILURE_TEXTS, consent_failure_text
from api.transactions.trigger_sync_contract import iso_ms

type ConsentMethod = Literal["same_device", "qr", "redirect"]
"""BankID in our screen (same_device, qr) or on the bank's own page (redirect)."""
type ConsentStep = Literal["identify", "consent"]

CONSENT_DAYS = 180
"""The consent is asked to last this long; the bank clamps it and validUntil comes back."""

CONNECTOR_QUOTA_EXCEEDED = "CONNECTOR_QUOTA_EXCEEDED"
"""Connect's refusal when the company already holds its one bank connection (or an attempt in progress)."""


def refused(code: str, details: Any = None, **fields: Any) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details, **fields)


def answered(data: Any) -> OperationOutcome:
  return OperationOutcome(ok=True, data=data)


RETURN_REQUIRED = refused("VALIDATION_ERROR", {"field": "return_to", "reason": "required_for_redirect"})


def is_quota_refusal(error: BaseException) -> bool:
  return isinstance(error, BankFeedError) and error.code == CONNECTOR_QUOTA_EXCEEDED


def provider_failure(error: BaseException, log: Any) -> OperationOutcome:
  """providerFailure: what a failed Connect call means for the person."""
  if isinstance(error, ConsentOverError):
    return refused("BANK_CONSENT_OVER", {"provider_code": error.provider_code})
  if not isinstance(error, BankFeedError):
    log.warning("bank provider failed unexpectedly", error=str(error))
    return refused("BANK_PROVIDER_REFUSED", {"provider_code": "UNEXPECTED_ERROR"})
  if error.code == BANK_FEED_NOT_FOUND:
    return refused("BANK_CONSENT_CHANGED", {"provider_code": error.provider_code})
  # One bank connection per company: another connection, or an attempt still in progress, holds the place. Not the bank's
  # refusal.
  if error.code == CONNECTOR_QUOTA_EXCEEDED:
    return refused("BANK_CONNECTION_IN_PROGRESS")
  # The bank's own code reaches the log: the response names it only in details, and the route logs the generic refusal.
  log.warning("bank provider refused", code=error.code, provider_code=error.provider_code, status=error.status, retryable=error.retryable)
  # A code the provider has a sentence for is that sentence on screen (Nordea Corporate Netbank's missing logon id,
  # Handelsbanken's missing third-party access, a mismatched agreement, ...): most are fixed by the person at the bank, which
  # the generic refusal never tells them.
  known = OPEN_BANKING_FAILURE_TEXTS.get(js_trim(error.provider_code).upper()) if error.provider_code else None
  details = {"provider_code": error.provider_code if error.provider_code is not None else error.code}
  if error.provider_code:
    details["provider_text"] = consent_failure_text(error.provider_code).sv
  return refused("BANK_PROVIDER_UNAVAILABLE" if error.retryable else "BANK_PROVIDER_REFUSED", details, message_sv=known.sv if known else None)


def database_failure(error: BaseException) -> OperationOutcome:
  """databaseFailure: a database refusal raised by name (the finalize, selection and supersede RPCs) keeps that name as its
  code. An open stub of another module is no refusal and stays an error."""
  if isinstance(error, NotImplementedError):
    raise error
  # A refusal written for the reader (the bank accounts the plan includes, a selection naming its account) keeps its sentence.
  readable = user_facing_code(error)
  if readable and has_error_entry(readable):
    details = getattr(error, "details", None)
    return refused(readable, details if isinstance(details, Mapping | list) else None, message_sv=str(error))
  message = pg_error_message(error) if isinstance(error, DBAPIError) else str(error)
  if has_error_entry(message):
    return refused(message)
  code = pg_error_code(error) if isinstance(error, DBAPIError) else getattr(error, "code", None)
  if isinstance(code, str) and has_error_entry(code):
    return refused(code)
  if code == "P0002":
    return refused("NOT_FOUND")
  return refused("INTERNAL_ERROR", error=error)


def consent_step(sca_status: str | None) -> ConsentStep | None:
  """consentStep: which BankID step the person is at, from the bank's SCA status as the provider relays it: an identification
  first (authenticationStarted), then the consent signing. None when the status says neither."""
  if not sca_status:
    return None
  if re.search(r"authentic|identif", sca_status, re.IGNORECASE):
    return "identify"
  if re.search(r"authoris|started|sign|consent|scaMethodSelected", sca_status, re.IGNORECASE):
    return "consent"
  return None


def _challenge(challenge: Mapping[str, Any] | None) -> dict[str, Any] | None:
  if not challenge:
    return None
  return {key: challenge.get(key) for key in ("approach", "autostartToken", "qrData", "qrImage", "redirectUrl")}


def attempt_view(method: str, authorisation_id: str | None, progress: Mapping[str, Any]) -> dict[str, Any]:
  """attemptView: the BankID attempt in flight, as the browser renders it. `progress`: a signing's {state, challenge,
  failureCode, scaStatus}."""
  state = progress["state"]
  failure = (progress.get("failureCode") or "SIGNING_UNSUCCESSFUL") if state == "failed" else None
  return {
    "authorisation_id": authorisation_id,
    "method": method,
    "state": state,
    "challenge": _challenge(progress.get("challenge")) if state == "pending" else None,
    "sca_status": progress.get("scaStatus"),
    "step": consent_step(progress.get("scaStatus")) if state == "pending" else None,
    "failure_code": failure,
    "failure_text": consent_failure_text(failure).sv if failure else None,
  }


def connection_view(row: Mapping[str, Any]) -> dict[str, Any]:
  """connectionView: the connection as the dashboard shows it."""
  return {
    "connection_id": row["id"],
    "bank_name": row["bank_name"],
    "bic": row["bic"],
    "provider": row["provider"],
    "status": row["status"],
    "consent_expires": row["consent_expires"],
    "last_synced_at": row["last_synced_at"],
    "initial_sync_completed_at": row["initial_sync_completed_at"],
    "error_message": row["error_message"],
    "accounts": [
      {
        "uid": a["uid"],
        "name": a.get("name"),
        "iban": a.get("iban"),
        "currency": a.get("currency"),
        "enabled": a.get("enabled") is not False,
        "ledger_account": a.get("ledger_account"),
        "usage": a.get("usage"),
      }
      for a in row["accounts_data"] or []
    ],
  }


def bank_view(bank: Mapping[str, Any], reached: bool) -> dict[str, Any]:
  """One bank of the list. `reached`: Open Payments reaches the bank for this company: not on the coverage list
  (bank_feed_coverage), or the company is in the pilot for those (reaches_uncovered_banks)."""
  return {
    "bic": bank["bic"],
    "name": bank["name"],
    "logo_url": bank.get("logoUrl"),
    "decoupled": bank.get("decoupled"),
    "redirect": bank.get("redirect"),
    "reached": reached,
  }


def bank_details_view(bank: Mapping[str, Any]) -> dict[str, Any]:
  """One bank's details as the flow needs them: how a person signs there, and the sparbanker behind a shared BIC."""
  return {
    "bic": bank["bic"],
    "name": bank["name"],
    "decoupled": bank.get("decoupled"),
    "redirect": bank.get("redirect"),
    "affiliates": [{"id": a["id"], "name": a["name"]} for a in bank["affiliates"]],
    "transaction_history_max_days": bank.get("transactionHistoryMaxDays"),
    "extended_transaction_history_max_days": bank.get("extendedTransactionHistoryMaxDays"),
  }


def consent_expires_at(valid_until: str) -> str:
  """The consent grants access through its last day: the bank's day ends at midnight in Stockholm, not in UTC."""
  return end_of_day_iso_stockholm(valid_until)


def valid_until_requested(now: float) -> str:
  return iso_ms(now + CONSENT_DAYS * 24 * 60 * 60 * 1000)[:10]


def to_stored_accounts(accounts: Sequence[Mapping[str, Any]], observed_at: str) -> list[dict[str, Any]]:
  """toStoredAccounts: the consent's accounts as accounts_data entries. The company's accounts (usage ORGA) start selected; the
  signer's own (PRIV) do not and keep only what the picker shows (no balance, no owner name: accounts_data is readable by every
  member of the company). When the bank reports no usage at all, every account starts selected."""
  any_usage = any(a.get("usage") in ("ORGA", "PRIV") for a in accounts)
  stored: list[dict[str, Any]] = []
  for a in accounts:
    enabled = a.get("usage") == "ORGA" if any_usage else True
    entry: dict[str, Any] = {"uid": a["uid"], "currency": a["currency"].upper(), "enabled": enabled}
    shown = {"iban": normalize_iban(a.get("iban")), "bban": a.get("bban"), "name": a.get("name"), "usage": a.get("usage")}
    entry.update({key: value for key, value in shown.items() if value})
    if enabled and a.get("balance") is not None:
      entry["balance"] = a["balance"]
      if a.get("availableBalance") is not None:
        entry["available_balance"] = a["availableBalance"]
      entry["balance_updated_at"] = observed_at
    stored.append(entry)
  return stored


def is_co_signing(attempt: Mapping[str, Any] | None) -> bool:
  """Whether the row's attempt is a co-signer's: the consent was partly signed before this BankID."""
  return attempt is not None and (attempt.get("state") == "partially_authorised" or attempt.get("co_signing") is True)


def consent_party_for(party: Mapping[str, Any], method: str) -> dict[str, Any]:
  """consentPartyFor: the party a consent is created with, for the method it will be signed with. A bank that signs both ways
  fixes the flow when the consent is created (TPP-Redirect-Preferred, the party's redirectPreferred): a consent created for
  BankID in our screen refuses a signing on the bank's own page ("request does not match the SCA flow the resource was created
  with", SEB, every "Signera hos banken" from a phone, 2026-10-30 to 2026-11-10). So the choice of the bank's page is made
  before the consent exists and goes with it. A bank with one way to sign ignores the preference."""
  return {**party, "redirectPreferred": True} if method == "redirect" else dict(party)


def chosen_ibans(row: Mapping[str, Any]) -> list[dict[str, str]]:
  """The accounts Svea's second consent names."""
  selection = (row["consent_attempt"] or {}).get("selection") or {}
  chosen = {a["uid"] for a in selection.get("accounts") or [] if a["enabled"]}
  return [{"iban": iban} for a in row["accounts_data"] or [] if a["uid"] in chosen and (iban := normalize_iban(a.get("iban")))]


def second_consent_selection(
  chosen: Sequence[Mapping[str, Any]], listed: Sequence[Mapping[str, Any]], second: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]] | None:
  """secondConsentSelection: Svea's earlier choice, as the accounts of the second consent. The choice covers every account the
  listing consent listed, chosen or not; the second consent names the chosen ones by IBAN, and the accounts it lists can leave
  the others out and carry ids of their own. So each account it lists takes the choice of the listed account with the same IBAN
  and currency (by id when it has no IBAN), and an account it left out is not part of the selection at all: saved as it was, the
  choice named accounts the connection no longer has, and the save was refused. None when a chosen account is not among the
  accounts it lists, or one choice would go to two of them."""
  by_uid = {choice["uid"]: at for at, choice in enumerate(chosen)}
  by_account: dict[str, int] = {}
  # An id names the same account only where the listed account had no IBAN: a listed account with one is known by it, whatever
  # id now carries.
  keyed: set[str] = set()
  for account in listed:
    key = physical_account_key(account)
    if key is None:
      continue
    keyed.add(account["uid"])
    if account["uid"] in by_uid:
      by_account[key] = by_uid[account["uid"]]
  matched: list[int] = []
  selection: list[dict[str, Any]] = []
  for account in second:
    key = physical_account_key(account)
    at = by_account.get(key) if key else None
    if at is None and account["uid"] not in keyed:
      at = by_uid.get(account["uid"])
    if at is not None:
      matched.append(at)
    choice = chosen[at] if at is not None else {}
    selection.append({"uid": account["uid"], "enabled": choice.get("enabled") is True, "ledgerAccount": choice.get("ledger_account")})
  covered = len(set(matched)) == len(matched) and all(not choice["enabled"] or at in matched for at, choice in enumerate(chosen))
  return selection if covered else None
