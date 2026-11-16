"""VAT registration and the moms a booking carries (port of lib/bookkeeping/vat-registration.ts, in part: ported early
by bookkeeping.api.03 for the booking templates are VatRegistration, NO_VAT_TREATMENT, isNotVatRegistered and
vatTreatmentForRegistration; sellerVatIsCost, foldSellerVatIntoCost and sellerVatAsCostNote stay with
bookkeeping.api.09, with vat-registration.test.ts).

Icke momsregistrerad verksamhet has no deduction right for input VAT (avdragsrätt, 13 kap. ML 2023:200) and charges
no output VAT, so a bank transaction booked for such a company carries no moms line: input VAT on 2641 could never be
reclaimed and output VAT on 26xx would never be declared. Reverse charge stays allowed: self-assessment is a separate
obligation from deduction.

The seam is the VAT treatment itself. Every mapping-result builder (category, static template, counterparty
template, DB mapping rule) resolves its treatment through vat_treatment_for_registration before it emits lines, so a
non-registered company books exactly the lines it would for an exempt supply. Callers pass
company_settings.vat_registered as they loaded it; only an explicit False changes anything, so a caller that does
not load the flag (None) books exactly as before.
"""

from typing import Any, Literal

type VatRegistration = bool | None

NO_VAT_TREATMENT: Literal["exempt"] = "exempt"
"""The treatment a rate-bearing booking resolves to for a non-registered company."""

_RATE_BEARING = frozenset({"standard_25", "reduced_12", "reduced_6"})


def is_not_vat_registered(vat_registered: Any) -> bool:
  """Only an explicit False (`=== false`)."""
  return vat_registered is False


def vat_treatment_for_registration[T](treatment: T, vat_registered: Any) -> T | Literal["exempt"]:
  """The treatment a booking uses given the company's VAT registration: a rate-bearing treatment becomes exempt for a
  non-registered company; every other treatment (reverse charge, export, exempt, none) passes through, as does
  everything for a registered company."""
  if not is_not_vat_registered(vat_registered):
    return treatment
  return NO_VAT_TREATMENT if isinstance(treatment, str) and treatment in _RATE_BEARING else treatment
