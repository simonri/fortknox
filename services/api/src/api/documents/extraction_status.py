"""The status GET /documents/{id}/extraction-status derives (deriveExtractionStatus of
src/app/api/documents/[id]/extraction-status/route.ts).

  running     : extracted_at IS NULL and this deployment has AI configured (the pipeline hasn't stamped yet)
  succeeded   : extracted_at IS NOT NULL AND extracted_data IS NOT NULL
  disabled    : no extraction will ever happen and that is not the document's fault: AI not configured (extracted_at
                NULL + unconfigured, or stamped skipped:ai_unconfigured), not entitled (skipped:no_ai_entitlement), a
                sandbox or client opt-out, or a document the system generated itself (skipped:system_generated)
  unsupported : any other skipped:* (HEIC, ZIP, no vision model, ...)
  failed      : extracted_at IS NOT NULL AND extracted_data IS NULL AND extraction_model = 'failed:*'
"""

from typing import Any, Literal

type DocumentExtractionStatus = Literal["running", "succeeded", "failed", "unsupported", "disabled"]

_QUIET_SKIPS = frozenset({"skipped:ai_unconfigured", "skipped:no_ai_entitlement", "skipped:sandbox", "skipped:client_opt_out", "skipped:system_generated"})


def _truthy(value: Any) -> bool:
  """JS truthiness of a column value: an empty string is falsy, an empty object is not."""
  if value is None or value is False:
    return False
  if isinstance(value, str):
    return value != ""
  if isinstance(value, int | float):
    return value != 0
  return True


def derive_extraction_status(row: dict[str, Any], ai_configured: bool) -> DocumentExtractionStatus:
  if not _truthy(row.get("extracted_at")):
    return "running" if ai_configured else "disabled"
  if _truthy(row.get("extracted_data")):
    return "succeeded"
  model = row.get("extraction_model") or ""
  if model in _QUIET_SKIPS:
    return "disabled"
  if model.startswith("skipped:"):
    return "unsupported"
  return "failed"
