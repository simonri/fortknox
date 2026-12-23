"""The VAT treatment one customer-invoice line books under (port of lib/bookkeeping/invoice-line-vat-treatment.ts,
ported early by bookkeeping.delta.17): the rule the ledger's invoice line builders apply, and the invoice VAT rules
build on."""

from typing import Any

from api.bookkeeping.gross_split import treatment_for_rate
from api.money import to_double


def get_vat_treatment_for_rate(rate: Any) -> str:
  """A numeric VAT rate in percent (25, 12, 6, 0) as a VatTreatment: 0 is exempt, any other rate falls back to
  standard_25."""
  percent = to_double(rate)
  return treatment_for_rate(percent / 100) or ("exempt" if percent == 0 else "standard_25")


def is_zero_rated_invoice_treatment(treatment: str | None) -> bool:
  """The invoice treatments under which a 0 % line is not momsfri: the buyer accounts for the VAT (reverse charge, EU
  or domestic) or the supply leaves the EU (export). Their 0 % lines book the treatment's statutory revenue account,
  never a per-line override, so the sale lands in its own ruta, and they are never deferred."""
  return treatment in ("reverse_charge", "reverse_charge_domestic", "export")


def is_outside_scope_invoice_treatment(treatment: str | None) -> bool:
  """The invoice treatment under which a 0 % line carries no Swedish VAT because it is not a supply made in Sweden at
  all (dröjsmålsränta on a räntefaktura): neither momsfri nor zero-rated (no ruta). Its lines keep their own account."""
  return treatment == "outside_scope"


def resolve_line_vat_treatment(rate: Any, invoice_treatment: str | None) -> str:
  """The treatment one invoice line books under: a 0 % line takes the invoice's zero-rated or outside-scope treatment,
  any other line its own rate's."""
  if (
    to_double(rate) == 0 and invoice_treatment and (is_zero_rated_invoice_treatment(invoice_treatment) or is_outside_scope_invoice_treatment(invoice_treatment))
  ):
    return invoice_treatment
  return get_vat_treatment_for_rate(rate)
