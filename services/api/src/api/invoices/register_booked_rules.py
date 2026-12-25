"""src/lib/invoices/register-booked-rules.ts: the rules for registering an invoice its verifikat already booked, shared by
the kundreskontra (register-booked-invoice.ts) and the leverantörsreskontra (api.supplier_invoices.register_booked): the
same amounts and dates from the old system's reskontra, and the same check of the verifikat the agent named.

Behaving stub for purchasing.api.10 (the TS body) with rateGivingBack (ported early by invoicing.delta.09 for the
registration linker); invoicing.api.26 owns the file.
"""

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, TypedDict

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import days_between_iso, today_iso_stockholm
from api.common.invariants.reference_number import description_mentions_reference
from api.common.zod import RefineCtx, ZMoney, ZString, gt, refine, regex, transform, trim
from api.money import js_math_round, round_ore_double

_ORE_TOLERANCE = 0.005


def _whole_ore(n: float) -> bool:
  return abs(round_ore_double(n) - n) < 1e-9


type RegisteredAmountSchema = Annotated[ZMoney, gt(0, "must be greater than 0"), refine(_whole_ore, "must be in whole öre (at most two decimals)")]
"""registeredAmountSchema: a total or a remaining balance, positive, in whole öre."""

type ReskontraCurrencySchema = Annotated[ZString, trim(), transform(str.upper), regex(r"^[A-Z]{3}$", "must be an ISO 4217 code such as SEK")]
"""reskontraCurrencySchema: the invoice's currency per the reskontra. The supplier plan refuses anything but SEK."""


def refine_registration_dates_and_amounts(
  ctx: RefineCtx, *, invoice_date: str, due_date: str, total: Any, remaining_amount: Any = None, balance_as_of: str | None = None
) -> None:
  """refineRegistrationDatesAndAmounts: the due date is not before the invoice date, the remaining balance is not above the
  total, and a partly paid invoice names the reskontra's date (balance_as_of), on or after the invoice date and not in the
  future, because its paid part is a payment row dated that day. The amounts are the doubles Zod compares."""
  if due_date < invoice_date:
    ctx.add("Förfallodatum får inte vara före fakturadatum", ["due_date"])
  if remaining_amount is not None and remaining_amount > total + _ORE_TOLERANCE:
    ctx.add("Kvarvarande saldo får inte vara större än fakturans totalbelopp", ["remaining_amount"])
  partly_paid = remaining_amount is not None and 0 < remaining_amount < total - _ORE_TOLERANCE
  if partly_paid and not balance_as_of:
    ctx.add("Ange reskontrans datum (det datum kvarvarande saldo gäller) när fakturan är delvis betald", ["balance_as_of"])
  if balance_as_of and balance_as_of < invoice_date:
    ctx.add("Reskontrans datum får inte vara före fakturadatum", ["balance_as_of"])
  if balance_as_of and balance_as_of > today_iso_stockholm():
    ctx.add("Reskontrans datum får inte ligga i framtiden", ["balance_as_of"])


def registration_voucher_label(voucher: Mapping[str, Any]) -> str:
  """registrationVoucherLabel: the verifikat's name in messages, series and number, else the start of its id."""
  if voucher["voucher_series"] and voucher["voucher_number"] is not None:
    return format_voucher(voucher)
  return str(voucher["id"])[:8]


# The date corridor the migration linker accepts between an invoice and its verifikat. Outside it the verifikat is more
# likely another year's invoice with the same number and amount: warned, not refused, because the agent named it.
_ENTRY_DATE_DAYS_BEFORE = 14
_ENTRY_DATE_DAYS_AFTER = 90


class VoucherCorroborationWarning(TypedDict):
  code: Literal["REGISTER_VOUCHER_TEXT", "REGISTER_VOUCHER_DATE"]
  message_sv: str
  message_en: str


def voucher_corroboration_warnings(
  *, label: str, entry_date: str, invoice_date: str, texts: Sequence[str | None], references: Sequence[str | int | None]
) -> list[VoucherCorroborationWarning]:
  """voucherCorroborationWarnings: warnings, not refusals, when the verifikat does not look like the invoice's own: none of
  its texts names any of `references` (the invoice number first, which the message names), or it is dated outside the
  corridor."""
  warnings: list[VoucherCorroborationWarning] = []
  if not any(description_mentions_reference(text, reference) for reference in references for text in texts):
    warnings.append(
      {
        "code": "REGISTER_VOUCHER_TEXT",
        "message_sv": f"Verifikation {label} nämner inte fakturanummer {references[0]}: kontrollera att det är fakturans verifikation.",
        "message_en": f"Verifikat {label} does not mention invoice number {references[0]}: check that it is this invoice's verifikat.",
      }
    )
  days = days_between_iso(invoice_date, entry_date)
  if days < -_ENTRY_DATE_DAYS_BEFORE or days > _ENTRY_DATE_DAYS_AFTER:
    warnings.append(
      {
        "code": "REGISTER_VOUCHER_DATE",
        "message_sv": f"Verifikation {label} är daterad {entry_date} men fakturan {invoice_date}: kontrollera att det är fakturans verifikation.",
        "message_en": f"Verifikat {label} is dated {entry_date} but the invoice {invoice_date}: check that it is this invoice's verifikat.",
      }
    )
  return warnings


MAX_EXCHANGE_RATE = 100000
"""invoices_exchange_rate_check and supplier_invoices_exchange_rate_check."""


def rate_giving_back(total: float, total_sek: float, stated: float | None = None) -> float | None:
  """rateGivingBack: the rate a foreign-currency invoice takes from the verifikat that booked it (crm#1039), one that
  gives the booked kronor back, so the reskontra agrees with 151x/244x and a payment clears them exactly. The first of
  `stated` (the rate the verifikat's own line names), total_sek / total at four decimals and at six whose product lies
  within 0.004 kr of total_sek; else the quotient itself. None when no rate the column accepts exists."""
  if total == 0:
    return None
  quotient = total_sek / total
  if not 0 < quotient < MAX_EXCHANGE_RATE:
    return None
  for rate in (stated, *(js_math_round(quotient * 10**places) / 10**places for places in (4, 6))):
    if rate is not None and 0 < rate < MAX_EXCHANGE_RATE and abs(total * rate - total_sek) <= 0.004:
      return rate
  return quotient
