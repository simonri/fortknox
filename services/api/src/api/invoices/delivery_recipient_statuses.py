"""src/lib/invoices/delivery-recipient-statuses.ts (ported early by invoicing.api.01): the PII-free recipient
outcome shape of an invoice delivery and the masking helpers of the provider report."""

import re
from collections.abc import Mapping
from typing import Any

from api.common.zod import js_trim
from api.integrations.js_date import js_date_ms

_PROVIDER_STATUSES = frozenset({"delayed", "delivered", "complained", "bounced", "failed", "suppressed"})
_REFERENCE = re.compile(r"^(to|cc):[1-9][0-9]*$")


def sanitize_delivery_recipient_statuses(value: Any) -> dict[str, dict[str, str]]:
  """Keeps the public recipient-outcome shape PII-free even if an upstream RPC is widened accidentally. Only stable
  To/CC positions and known outcomes survive; raw addresses and BCC references are discarded."""
  if not value or not isinstance(value, dict):
    return {}
  sanitized: dict[str, dict[str, str]] = {}
  for reference, outcome in value.items():
    # JS `$` also matches before a final newline only with the m flag; without it, `$` is end of input.
    if not _REFERENCE.fullmatch(reference):
      continue
    if not outcome or not isinstance(outcome, dict):
      continue
    status = outcome.get("status")
    status_at = outcome.get("status_at")
    if not isinstance(status, str) or status not in _PROVIDER_STATUSES or not isinstance(status_at, str) or js_date_ms(status_at) is None:
      continue
    sanitized[reference] = {"status": status, "status_at": status_at}
  return sanitized


def _normalize_delivery_address(address: str) -> str:
  """Same normalization as apply_invoice_delivery_provider_event: lower(btrim())."""
  return js_trim(address).lower()


def unmatched_report_recipients(row: dict[str, list[str]], reported: list[str]) -> list[str]:
  """The addresses a provider report names that are not To, CC or BCC of the send."""
  known = {_normalize_delivery_address(a) for a in [*row["to_addresses"], *row["cc_addresses"], *row["bcc_addresses"]]}
  return [a for a in reported if _normalize_delivery_address(a) not in known]


def mask_address_to_domain(address: str) -> str:
  """Only the domain survives: the detail column is shown raw to every member."""
  at = address.rfind("@")
  if at < 0 or at == len(address) - 1:
    return "***"
  return f"***@{_normalize_delivery_address(address[at + 1 :])}"


_DESTRUCTIVE_STATUSES = frozenset({"bounced", "failed", "suppressed"})


def is_destructive_delivery_status(status: str | None) -> bool:
  """The outcomes that mean the invoice did not arrive."""
  return bool(status) and status in _DESTRUCTIVE_STATUSES


def annotate_unmatched_report_detail(status: str, detail: str | None, reported: list[str], unmatched: list[str]) -> str | None:
  """Appends who a destructive report was for when that is nobody in the send."""
  if not is_destructive_delivery_status(status):
    return detail
  if len(reported) > 0 and len(unmatched) < len(reported):
    return detail
  note = "(reported without a recipient)" if len(reported) == 0 else f"(reported for {', '.join(mask_address_to_domain(a) for a in unmatched)})"
  return f"{detail} {note}" if detail else note


def shows_recipient_breakdown(overall: str, statuses: Mapping[str, Mapping[str, Any]], recipient_count: int) -> bool:
  """Whether the per-recipient list adds anything to the overall status. With several recipients it always does; with
  one only when the two differ (a forward target bounced while the listed recipient's server accepted the mail)."""
  if not statuses:
    return False
  if recipient_count > 1:
    return True
  return any(outcome["status"] != overall for outcome in statuses.values())
