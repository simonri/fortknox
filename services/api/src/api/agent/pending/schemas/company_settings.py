"""The machine doors' rules for company settings (port of src/lib/pending-operations/schemas/company-settings.ts)."""

import re
from typing import Any

from api.common.zod import RefineCtx, js_trim
from api.invoices.email_recipients import MAX_INVOICE_EMAIL_COPY_RECIPIENTS
from api.mailer.invoice_templates import INVOICE_EMAIL_PLACEHOLDER_KEYS
from api.payment_files.service import validate_bankgiro_number, validate_plusgiro_number

_ALLOWED_PLACEHOLDER_LIST = " ".join(f"{{{key}}}" for key in INVOICE_EMAIL_PLACEHOLDER_KEYS)


def _unknown_placeholders(value: str) -> list[str]:
  """The tokens apply_placeholders (api.mailer.user_text) would leave in the mail, braces and all."""
  return [token for token in re.findall(r"\{[^{}]*\}", value) if js_trim(token[1:-1]).lower() not in INVOICE_EMAIL_PLACEHOLDER_KEYS]


def refine_invoice_settings(changes: Any, ctx: RefineCtx) -> None:
  """On top of the dashboard's field shapes, for settings.update: Luhn-checked Bankgiro and Plusgiro, the fixed set of invoice email
  placeholders (agents invent names, and an unknown one would reach the customer), and the cap on copy recipients."""
  if changes.bankgiro and not validate_bankgiro_number(changes.bankgiro):
    ctx.add("Invalid Bankgiro number", ["bankgiro"])
  if changes.plusgiro and not validate_plusgiro_number(changes.plusgiro):
    ctx.add("Invalid Plusgiro number", ["plusgiro"])

  copies = len(changes.invoice_email_cc_addresses or []) + len(changes.invoice_email_bcc_addresses or [])
  if copies > MAX_INVOICE_EMAIL_COPY_RECIPIENTS:
    ctx.add(f"Högst {MAX_INVOICE_EMAIL_COPY_RECIPIENTS} fasta kopiemottagare är tillåtna totalt", ["invoice_email_cc_addresses"])

  for lang in ("sv", "en"):
    texts = getattr(changes.invoice_email_texts, lang, None)
    for field in ("subject", "greeting", "body", "signoff"):
      value = getattr(texts, field, None)
      unknown = _unknown_placeholders(value) if isinstance(value, str) else []
      if unknown:
        ctx.add(f"Unknown placeholder {', '.join(unknown)}. Allowed placeholders: {_ALLOWED_PLACEHOLDER_LIST}", ["invoice_email_texts", lang, field])


def upgrade_legacy_company_settings_params(params: dict[str, Any]) -> dict[str, Any]:
  """update_company_settings rows staged before the tool became settings.update carry {changes: {..., default_our_reference}}: lifted to
  the operation's flat input, with the reference under its public name. Anything else passes through, for the commit's validation."""
  changes = params.get("changes")
  if set(params) != {"changes"} or not isinstance(changes, dict):
    return params
  return {"contact_person" if key == "default_our_reference" else key: value for key, value in changes.items()}
