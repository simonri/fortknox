"""Port of src/lib/collections/connection.ts (early, for invoicing.api.16): the company's collections connection as the ledger
stores it (collection_connections) and the pure mapping from the provider's answer to the row. Reads only; the writes live in
connection-service.ts (invoicing.api.17). A row is a mapping with the table's columns.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.observability.redact import iso_string
from api.invoices.collections_errors import COLLECTIONS_APPLICATION_NOT_RECEIVED
from api.invoices.collections_flags import NO_COLLECTION_OBLIGATIONS, CollectionObligations, CollectionsConnectionFacts
from api.invoices.collections_rows import Row, read_row

# What a person is asked to do about a connection in trouble.
HEALTH_ACTIONS = ("retry_later", "contact_support")


async def load_live_connection(session: AsyncSession, company_id: Any) -> Row | None:
  """The company's live connection (any state but disconnected), or None."""
  return await read_row(session, "SELECT * FROM collection_connections WHERE company_id = CAST(:c AS uuid) AND state <> 'disconnected'", c=str(company_id))


async def load_collection_obligations(session: AsyncSession, company_id: Any) -> CollectionObligations:
  """Open cases, unbooked collected payments and unbooked settlements, from the same function the database guard reads."""
  row = await read_row(session, "SELECT * FROM collection_obligation_counts(CAST(:c AS uuid))", c=str(company_id))
  if row is None:
    return NO_COLLECTION_OBLIGATIONS
  return {
    "openCases": int(row["open_cases"] or 0),
    "unbookedCollectedPayments": int(row["unbooked_collected_payments"] or 0),
    "unbookedSettlements": int(row["unbooked_settlements"] or 0),
  }


def connection_facts(row: Mapping[str, Any]) -> CollectionsConnectionFacts:
  """What collections_flags gates on."""
  return {
    "route": row["route"],
    "state": row["state"],
    "subStatus": row["sub_status"],
    "health": row["health"],
    "distributionEnabled": row["distribution_enabled"],
    "ladderMode": row["ladder_mode"],
    "displayName": row["display_name"],
    "providerRef": row["provider_ref"],
  }


def connection_view(row: Mapping[str, Any]) -> dict[str, Any]:
  """The connection as the settings page shows it: everything but the provider's handle."""
  return {
    "id": row["id"],
    "route": row["route"],
    "displayName": row["display_name"],
    "state": row["state"],
    "subStatus": row["sub_status"],
    "health": row["health"],
    "healthCause": row["health_cause"],
    "healthAction": row["health_action"],
    "providerTerms": row["provider_terms"],
    "catalogueTermsVersion": row["catalogue_terms_version"],
    "termsVersion": row["terms_version"],
    "consentedAt": row["consented_at"],
    "submittedAt": row["submitted_at"],
    "activatedAt": row["activated_at"],
    # Onboarding reached the provider: there is a handle to act on.
    "onboarded": row["connection_handle"] is not None,
    "settings": {
      "minimumAmount": row["minimum_amount"],
      "defaultStartStep": row["default_start_step"],
      "reminderFeeTermsSince": row["reminder_fee_terms_since"],
      "lateInterestPercent": row["late_interest_percent"],
      "lateInterestAgreedSince": row["late_interest_agreed_since"],
      "distributionEnabled": row["distribution_enabled"],
      "ladderMode": row["ladder_mode"],
      "ladderDaysAfterDue": row["ladder_days_after_due"],
      "clearingAccount": row["clearing_account"],
      "payoutAccount": row["payout_account"],
      "autoBookCollectedPayments": row["auto_book_collected_payments"],
      "autoBookSettlements": row["auto_book_settlements"],
    },
  }


def snapshot_patch(row: Mapping[str, Any], snapshot: Mapping[str, Any], now: datetime) -> dict[str, Any]:
  """The columns a successful provider answer sets. Two rules the provider cannot override:

  - The ledger alone ends a connection (cancel, disconnect), because ending is refused while work is open. A provider that
    reports the connection gone keeps the row live and asks a person to look (action_required).
  - A handle once stored is kept: a later answer without one never erases it."""
  ended = snapshot["state"] == "disconnected"
  state = row["state"] if ended else snapshot["state"]
  sub_status = None if state in ("active", "disconnected") else row["sub_status"] if ended else snapshot["subStatus"]
  at = iso_string(now)
  terms = snapshot["terms"]
  return {
    "state": state,
    "sub_status": sub_status,
    "provider_status": snapshot["providerStatus"],
    "provider_terms": {"version": terms["version"], "url": terms["url"], "accepted": terms["accepted"]} if terms else row["provider_terms"],
    "connection_handle": row["connection_handle"] if row["connection_handle"] is not None else snapshot["connectionHandle"],
    "activated_at": row["activated_at"] if row["activated_at"] is not None else at if state == "active" else None,
    "health": "action_required" if ended else "ok",
    "health_cause": "PROVIDER_DISCONNECTED" if ended else None,
    "health_action": "contact_support" if ended else None,
    "last_success_at": at,
    "failures_in_row": 0,
  }


# Errors that say "try again" rather than "something is wrong with this connection".
_TRANSIENT_CODES = frozenset({"CONNECTOR_UNREACHABLE", "CONNECTOR_RATE_LIMITED", "CONNECTOR_IDEMPOTENCY_IN_FLIGHT", "CONNECTOR_UPSTREAM_DISABLED"})


def failure_patch(row: Mapping[str, Any], *, code: str, retryable: bool, now: datetime) -> dict[str, Any]:
  """The run record after a failed provider call."""
  transient = retryable or code in _TRANSIENT_CODES
  return {
    "health": "degraded" if transient else "action_required",
    "health_cause": code,
    "health_action": "retry_later" if transient else "contact_support",
    "failures_in_row": row["failures_in_row"] + 1,
    "last_error_code": code,
    "last_error_at": iso_string(now),
  }


LOST_APPLICATION_AFTER_MS = 10 * 60 * 1000
"""How long a sent application may go without the provider holding it before the status read hands the form back. Well past
every deadline on the way (the onboarding route's 150 seconds, the service's 150-second request lease), so a send still under way
is never taken for a lost one."""


def is_lost_application(row: Mapping[str, Any], snapshot: Mapping[str, Any], now: datetime) -> bool:
  """Whether a sent application never reached the provider: sent long enough ago, no handle on either side, and the provider
  reports nothing started. Without this the page would say "submitted" forever and offer no way to send again."""
  if not row["submitted_at"] or row["connection_handle"] or snapshot["connectionHandle"]:
    return False
  if snapshot["state"] != "connecting" or snapshot["subStatus"] != "not_started":
    return False
  return (now - datetime.fromisoformat(row["submitted_at"])).total_seconds() * 1000 >= LOST_APPLICATION_AFTER_MS


def lost_application_patch() -> dict[str, Any]:
  """The row for a lost application: the form comes back, with the reason shown above it."""
  return {"submitted_at": None, "health": "degraded", "health_cause": COLLECTIONS_APPLICATION_NOT_RECEIVED, "health_action": "retry_later"}
