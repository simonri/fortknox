"""The stored VAT submission state of one period (src/extensions/general/skatteverket/lib/submission-state.ts): extension_data
`submission_<YYYYMM>` as the lock step writes it, read back so the Moms page can prompt for the signature (crm#1478)."""

from typing import Any

from api.common.js_json import json_parse


def awaiting_signature_of(raw: Any) -> dict[str, Any] | None:
  """{signeringsLank, updatedAt} while the period's declaration waits for a signature, else None."""
  state = raw
  if isinstance(raw, str):
    try:
      state = json_parse(raw)
    except ValueError:
      return None  # An unreadable state only means no signing prompt.
  if not isinstance(state, dict) or state.get("status") != "draft_locked":
    return None
  link, updated_at = state.get("signeringsLank"), state.get("updatedAt")
  # Rendered as a link: only Skatteverket's https address, never a stored value that could carry another scheme.
  if not isinstance(link, str) or not link.startswith("https://"):
    return None
  return {"signeringsLank": link, "updatedAt": updated_at if isinstance(updated_at, str) else None}
