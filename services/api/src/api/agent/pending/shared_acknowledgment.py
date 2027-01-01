"""One acknowledgment for many routine high-risk operations (the server half of
src/lib/pending-operations/shared-acknowledgment.ts; the summary and the id chunks are the page's).

High risk keeps an operation out of bulk approval: each one is confirmed on its own. An agent that books a Stripe connection
proposes one samlingsverifikat per day, and a synced webshop one verifikat per order: those groups may be approved in bulk
under ONE explicit acknowledgment. The tier is unchanged on purpose, and the bulk-commit route re-derives the group from the
stored operation: a client cannot widen it.
"""

from collections.abc import Mapping
from typing import Any

from api.agent.pending_operation_limits import SharedAcknowledgmentGroup
from api.common.zod import js_trim


def _has_text(value: Any) -> bool:
  return isinstance(value, str) and js_trim(value) != ""


def shared_acknowledgment_group(op: Mapping[str, Any]) -> SharedAcknowledgmentGroup | None:
  """The group of a high-risk operation, or None when it must be confirmed on its own: a link to an existing verifikat, a
  reviewed duplicate override, any compliance or VAT warning, or a webshop order whose suggestion warned."""
  if op["risk_level"] != "high":
    return None
  preview = op.get("preview_data") or {}
  if op["operation_type"] == "book_webshop_order":
    return _webshop_order_group(preview)
  if op["operation_type"] != "bulk_book_transactions":
    return None
  params = op.get("params") or {}
  if _has_text(params.get("existing_journal_entry_id")):
    return None
  # allow_duplicate is the pre-upgrade name of force (operations/transactions.ts upgradeParams).
  if params.get("force") is True or params.get("allow_duplicate") is True:
    return None
  if _has_text(preview.get("compliance_warning")):
    return None
  warnings = preview.get("vat_warnings")
  return None if isinstance(warnings, list) and warnings else "bulk_book_create_new"


def _webshop_order_group(preview: Mapping[str, Any]) -> SharedAcknowledgmentGroup | None:
  if _has_text(preview.get("compliance_warning")) or preview.get("warnings") != []:
    return None
  # The verifikat a staged webshop order booking previews.
  entry = preview.get("journal_entry")
  lines = entry.get("lines") if isinstance(entry, dict) else None
  return "webshop_order_book" if isinstance(lines, list) and lines else None
