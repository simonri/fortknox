"""The company's org number (port of src/lib/company/org-number.ts; effectiveOrgNumber ported early by
tenancy.delta.06 for the byrå overview, the rest is tenancy.api.06's)."""

from api.common.invariants.org_number import org_number_key


def effective_org_number(settings_value: str | None, company_value: str | None) -> str | None:
  """The org number to show: the settings copy when it is one, else the companies copy when that is one, else
  whichever is non-empty (settings first). An empty or whitespace copy hides nothing."""
  settings = (settings_value or "").strip() or None
  company = (company_value or "").strip() or None
  if org_number_key(settings) is not None:
    return settings
  if org_number_key(company) is not None:
    return company
  return settings if settings is not None else company
