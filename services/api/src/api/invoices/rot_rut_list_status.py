"""The ROT/RUT begäran state of one invoice, as the invoice list reads it (port of
src/lib/invoices/rot-rut-list-status.ts, ported early by invoicing.api.02).

One predicate for the ROT/RUT column, the filter and its counts, so the three cannot drift. The list embeds
rot_rut_payout_request_items with their parent request; this only decides which request speaks for the invoice. The
enforce_single_active_rot_rut_request trigger keeps an invoice in at most ONE active begäran, so the active one is the
state; without one the newest historical row (an avslag or a cancelled file) explains the invoice. Without any request
a paid invoice carrying a deduction is waiting for its begäran ('claimable'), except a grön teknik one, whose payout is
requested in Skatteverkets e-tjänst and reads 'etjanst'.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, get_args

from api.invoices.rot_rut_rules import deduction_kinds_of

type RotRutRequestStatus = Literal["generated", "submitted", "paid", "partially_paid", "rejected", "cancelled"]
ROT_RUT_REQUEST_STATUSES: tuple[RotRutRequestStatus, ...] = get_args(RotRutRequestStatus.__value__)

# Request statuses that no longer hold the invoice: history, not state.
_INACTIVE_REQUEST_STATUSES = ("cancelled", "rejected")

type RotRutListFilter = Literal["all", "claimable", "generated", "submitted", "paid", "partially_paid", "rejected"]
# The filter's values: `cancelled` and `etjanst` are column states, not views of their own.
ROT_RUT_LIST_FILTERS: tuple[RotRutListFilter, ...] = get_args(RotRutListFilter.__value__)


def _is_gron_teknik_only(invoice: Mapping[str, Any]) -> bool:
  kinds = deduction_kinds_of(invoice.get("deduction_lines") or [])
  return bool(kinds) and all(kind == "gron_teknik" for kind in kinds)


def _requests_of(invoice: Mapping[str, Any]) -> list[Mapping[str, Any]]:
  requests: list[Mapping[str, Any]] = []
  for item in invoice.get("rot_rut_items") or []:
    embedded = item.get("request")
    if not embedded:
      continue
    if isinstance(embedded, list):
      requests.extend(embedded)
    else:
      requests.append(embedded)
  return requests


def rot_rut_list_state_of(invoice: Mapping[str, Any]) -> str | None:
  """A request status, 'claimable', 'etjanst' or None."""
  requests = [r for r in _requests_of(invoice) if r.get("status") in ROT_RUT_REQUEST_STATUSES]
  active = next((r for r in requests if r["status"] not in _INACTIVE_REQUEST_STATUSES), None)
  if active is not None:
    return active["status"]
  if requests:
    # Newest first; a tie keeps the first one, as the stable sort did.
    newest = max(requests, key=lambda r: r["created_at"])
    return newest["status"]
  deduction_total = invoice.get("deduction_total")
  if (deduction_total if deduction_total is not None else 0) > 0 and invoice.get("status") == "paid":
    return "etjanst" if _is_gron_teknik_only(invoice) else "claimable"
  return None


def parse_rot_rut_list_filter(param: str | None) -> str | None:
  if not param:
    return None
  return param if param in ROT_RUT_LIST_FILTERS else None


def payout_dialog_type_for(invoices: Sequence[Mapping[str, Any]]) -> Literal["rot", "gron_teknik"]:
  """The list the payout dialog opens on: grön teknik when every invoice carrying a deduction is grön teknik,
  otherwise ROT, as it always has."""
  saw_gron_teknik = False
  for invoice in invoices:
    kinds = deduction_kinds_of(invoice.get("deduction_lines") or [])
    if any(kind != "gron_teknik" for kind in kinds):
      return "rot"
    if kinds:
      saw_gron_teknik = True
  return "gron_teknik" if saw_gron_teknik else "rot"


def matches_rot_rut_list_filter(invoice: Mapping[str, Any], filter_: str) -> bool:
  if filter_ == "all":
    return True
  return rot_rut_list_state_of(invoice) == filter_
