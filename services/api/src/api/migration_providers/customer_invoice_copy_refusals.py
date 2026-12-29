"""Customer invoice copies Fortnox will not hand out (port of
src/extensions/general/arcim-migration/lib/customer-invoice-copy-refusals.ts, ported early by import_export.api.03).

The underlag import asks Fortnox for each migrated customer invoice as PDF (the preview action). For some invoices Fortnox
answers with a client error on that one invoice, and asking again gives the same answer: each run used to ask every such
invoice again and log an error for each. An answer like that is kept per invoice, with Fortnox's own code and sentence,
in extension_data under the company. A later run counts the invoice as not fetched without a call until the answer is
COPY_REFUSAL_RETRY_AFTER_MS old: then it is asked once more, so a cause cured in Fortnox is picked up without anybody
clearing anything.

Only answers about the one invoice are kept. A dead token (401), a rate limit (429) and anything a retry may cure are
handled by their own paths, as is a refused scope or licence.
"""

import json
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Final, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.auth.dates import js_date_parse
from api.migration_providers.provider_errors import FortnoxApiError, fortnox_api_error_code, fortnox_error_message

_EXTENSION_ID: Final = "arcim-migration"
CUSTOMER_INVOICE_COPY_REFUSALS_KEY: Final = "customer_invoice_copy_refusals"
"""extension_data key, per company: `{accountKey: {documentNumber: CopyRefusal}}`."""
COPY_REFUSAL_RETRY_AFTER_MS: Final = 7 * 24 * 60 * 60_000
MAX_KEPT_COPY_REFUSALS: Final = 5000
"""Kept per Fortnox account; past it the newest are not kept (and so asked again)."""
_RETRYABLE_CLIENT_STATUSES: Final = (401, 408, 425, 429)


class CopyRefusal(TypedDict):
  status: int
  code: str | None
  """Fortnox's numeric error code, when the body names one."""
  message: str | None
  at: str
  """When Fortnox answered (ISO)."""


def permanent_copy_refusal(error: object, now_ms: float) -> CopyRefusal | None:
  """What Fortnox answered when the answer is about this one invoice and will not change by asking again."""
  if not isinstance(error, FortnoxApiError) or not 400 <= error.status_code < 500 or error.status_code in _RETRYABLE_CLIENT_STATUSES:
    return None
  at = datetime.fromtimestamp(now_ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
  return {"status": error.status_code, "code": fortnox_api_error_code(error), "message": fortnox_error_message(error), "at": at}


def _still_holds(refusal: Any, now_ms: float) -> bool:
  if not isinstance(refusal, dict) or isinstance(refusal.get("status"), bool) or not isinstance(refusal.get("status"), int | float):
    return False
  at = js_date_parse(refusal["at"]) if isinstance(refusal.get("at"), str) else None
  return at is not None and now_ms - at < COPY_REFUSAL_RETRY_AFTER_MS


def current_copy_refusals(value: Any, account_key: str, now_ms: float) -> dict[str, CopyRefusal]:
  """The account's kept refusals that still hold at `now_ms`, by Fortnox document number."""
  account = value.get(account_key) if isinstance(value, dict) else None
  if not isinstance(account, dict):
    return {}
  return {number: refusal for number, refusal in account.items() if _still_holds(refusal, now_ms)}


async def _read_stored(session: AsyncSession, company_id: str) -> Any:
  found = await attempt(
    session,
    "SELECT value FROM extension_data WHERE company_id = CAST(:c AS uuid) AND extension_id = :e AND key = :k",
    {"c": company_id, "e": _EXTENSION_ID, "k": CUSTOMER_INVOICE_COPY_REFUSALS_KEY},
  )
  if found.error is not None:
    raise RuntimeError(f"customer invoice copy refusals not read: {db_message(found.error)}")
  return found.first["value"] if found.first else None


async def read_copy_refusals(session: AsyncSession, company_id: str, account_key: str, now_ms: float) -> dict[str, CopyRefusal]:
  return current_copy_refusals(await _read_stored(session, company_id), account_key, now_ms)


async def keep_copy_refusals(
  session: AsyncSession,
  *,
  company_id: str,
  user_id: str,
  account_key: str,
  added: Mapping[str, CopyRefusal],
  settled: Collection[str],
  now_ms: float,
) -> None:
  """Keep `added` for the account. Read again first, so another slice's refusals stay; what has expired, and what
  `settled` names (invoices that hold their copy by now), is dropped."""
  stored = await _read_stored(session, company_id)
  kept = {number: refusal for number, refusal in current_copy_refusals(stored, account_key, now_ms).items() if number not in settled}
  for number, refusal in added.items():
    if len(kept) >= MAX_KEPT_COPY_REFUSALS and number not in kept:
      break
    kept[number] = refusal
  value = {**(stored if isinstance(stored, dict) else {}), account_key: kept}
  written = await attempt(
    session,
    """INSERT INTO extension_data (user_id, company_id, extension_id, key, value)
       VALUES (CAST(:u AS uuid), CAST(:c AS uuid), :e, :k, CAST(:v AS jsonb))
       ON CONFLICT (company_id, extension_id, key) DO UPDATE SET user_id = EXCLUDED.user_id, value = EXCLUDED.value""",
    {"u": user_id, "c": company_id, "e": _EXTENSION_ID, "k": CUSTOMER_INVOICE_COPY_REFUSALS_KEY, "v": json.dumps(value)},
  )
  if written.error is not None:
    raise RuntimeError(f"customer invoice copy refusals not kept: {db_message(written.error)}")


class CopyRefusalCause(TypedDict):
  status: int
  code: str | None
  message: str | None
  count: int


def copy_refusal_causes(refusals: Iterable[CopyRefusal], limit: int = 5) -> list[CopyRefusalCause]:
  """The distinct answers among the refusals, most common first: what one log line per run names."""
  causes: dict[tuple[int, str, str], CopyRefusalCause] = {}
  for refusal in refusals:
    cause = causes.setdefault(
      (refusal["status"], refusal["code"] or "", refusal["message"] or ""),
      {"status": refusal["status"], "code": refusal["code"], "message": refusal["message"], "count": 0},
    )
    cause["count"] += 1
  return sorted(causes.values(), key=lambda cause: -cause["count"])[:limit]
