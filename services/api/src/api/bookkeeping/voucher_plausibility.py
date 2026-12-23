"""Booking-time plausibility checks for a verifikat whose lines a person or an agent typed (port of
src/lib/bookkeeping/voucher-plausibility.ts): the manual voucher, inbox "Bokför direkt", a bank row booked on edited
lines, and the MCP and v1 vouchers.

Structured flows compute VAT from a rate and a base and stay inside the legal rates. Typed lines do not: Accounted's
sweep of production on 2026-10-26 found 16-22 % of the typed doors' VAT vouchers off every legal ratio, and hand checks
confirmed the shapes below as real errors.

Every finding is a warning the person confirms, never a refusal, because each shape has a lawful exception: an
insurer-paid repair invoice carries more VAT than the cost the policyholder pays, a business without deduction right
books reverse-charge output with no input, a bad-debt write-off reduces output VAT next to a cost. Low ratios are never
flagged: the representation cap, partial deduction and VAT-free fee lines all lower the VAT share lawfully.

The VAT accounts are classified by the momsdeklaration's own account table (moms_box_mapping), so a check and the
declaration read an account the same way. Pure: lines in, warnings out.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, get_args

from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.gross_split import net_vat
from api.bookkeeping.line_side import js_number_or_zero
from api.common.format import format_amount
from api.common.invariants.account_number import is_account_number
from api.common.js_json import js_number
from api.money import from_double, js_math_round, round_ore_double
from api.vat.moms_box_mapping import get_box_for_account

type VoucherWarningCode = Literal[
  "INPUT_VAT_ABOVE_RATE",
  "OUTPUT_VAT_ABOVE_RATE",
  "INPUT_VAT_ON_OUTPUT_ACCOUNT",
  "REVERSE_CHARGE_ONE_SIDED",
  "REVENUE_DEBITED_IN_PURCHASE",
  "POSSIBLE_DUPLICATE_VOUCHER",
  "BANK_MOVEMENT_ALREADY_BOOKED",
  "VAT_PERIOD_ALREADY_FILED",
  # A rättelse moved out of a locked period that changes VAT (lib/vat/moved-correction-vat.ts).
  "VAT_OF_MOVED_CORRECTION",
  # The verifikat settles kundfordringar or leverantörsskulder by exactly what an open invoice has left to pay.
  "OPEN_INVOICE_COVERS_POSTING",
  # A 45xx/4598 basis pair beside an account that reports ruta 20-24 itself: the purchase counted twice.
  "REVERSE_CHARGE_BASIS_TWICE",
]
VOUCHER_WARNING_CODES: tuple[VoucherWarningCode, ...] = get_args(VoucherWarningCode.__value__)
"""Every warning a typed verifikat can get: the plausibility and duplicate checks, and the blocks' own
(voucher_block_warnings)."""

type InvoiceSide = Literal["supplier", "customer"]
"""Whose invoice a verifikat settles or registers."""

type Line = Mapping[str, Any]
type Matches = Callable[[str], bool]

# The highest Swedish VAT rate: no VAT line can exceed this share of what it applies to.
_MAX_VAT_RATE = 0.25
# Room for per-line öre rounding and öresutjämning before a ratio counts as too high.
_RATIO_TOLERANCE_KR = 1


def _in_range(account: str, low: str, high: str) -> bool:
  return is_account_number(account) and low <= account <= high


def _is_domestic_output_vat(account: str) -> bool:
  return account.startswith("26") and get_box_for_account(account) in ("10", "11", "12")


def _is_reverse_charge_output_vat(account: str) -> bool:
  return get_box_for_account(account) in ("30", "31", "32")


def _is_import_output_vat(account: str) -> bool:
  return get_box_for_account(account) in ("60", "61", "62")


def _is_reverse_charge_input_vat(account: str) -> bool:
  return account in ("2645", "2647")


def _is_input_vat(account: str) -> bool:
  return get_box_for_account(account) == "48"


def _is_revenue(account: str) -> bool:
  return _in_range(account, "3000", "3999")


def _is_revenue_proper(account: str) -> bool:
  """37xx are revenue corrections (lämnade rabatter, öresutjämning): debited in the normal course."""
  return _is_revenue(account) and not _in_range(account, "3700", "3799")


def _is_cost_base(account: str) -> bool:
  """What a purchase's VAT applies to: costs, fixed assets and inventory, prepaid costs."""
  return _in_range(account, "4000", "8999") or _in_range(account, "1000", "1499") or _in_range(account, "1700", "1799")


def _is_receivable(account: str) -> bool:
  return _in_range(account, "1500", "1599")


def _is_supplier_liability(account: str) -> bool:
  return _in_range(account, "2440", "2449")


def _is_customer_receivable(account: str) -> bool:
  """Kundfordringar: what a customer invoice is booked on, and paid off."""
  return _in_range(account, "1510", "1519")


def _is_money_movement_charge(account: str) -> bool:
  """What moving money between accounts leaves on a verifikat besides the accounts themselves: the bank's charge (657x
  Bankkostnader), the exchange difference a conversion realises (796x, and 843x on liabilities) and what the bank credits
  (83xx: interest, cashback, exchange gains on receivables). Nobody sells any of them with a receipt: the bank statement
  or the payment provider's report is the underlag (crm#1783)."""
  return any(_in_range(account, low, high) for low, high in (("6570", "6579"), ("7960", "7969"), ("8300", "8399"), ("8430", "8439")))


def _is_exchange_gain(account: str) -> bool:
  """The exchange gain a conversion realises (396x), beside the losses of _is_money_movement_charge."""
  return _in_range(account, "3960", "3969")


def _sum(lines: Sequence[Line], match: Matches, side: Literal["debit", "credit", "net_debit", "net_credit"]) -> float:
  total = 0.0
  for line in lines:
    if not match(line["account_number"]):
      continue
    debit, credit = js_number_or_zero(line.get("debit_amount")), js_number_or_zero(line.get("credit_amount"))
    total += {"debit": debit, "credit": credit, "net_debit": debit - credit, "net_credit": credit - debit}[side]
  return round_ore_double(total)


def _accounts_where(lines: Sequence[Line], match: Callable[[Line], bool]) -> list[str]:
  return sorted({line["account_number"] for line in lines if match(line)})


def _debited(line: Line) -> bool:
  return js_number_or_zero(line.get("debit_amount")) > 0


def _kr(amount: float) -> str:
  return f"{format_amount(amount)} kr"


def _percent(part: float, whole: float) -> float:
  return js_math_round(part / whole * 1000) / 10


def books_purchase(lines: Sequence[Line]) -> bool:
  """booksPurchase: whether a verifikat booked a purchase at all: a cost, an asset or a prepaid cost, a supplier invoice,
  or input VAT on the debit side, where only a purchase puts it. A verifikat with none of them moved money without buying
  anything (a sale, a share issue, a transfer between the company's own accounts, a currency conversion, a tax, loan or
  dividend settlement), so no receipt exists for it. A bank charge or an exchange difference is no purchase on its own;
  next to a cost it changes nothing. Kvittojakten reads it."""
  return any(
    (_is_cost_base(account) and not _is_money_movement_charge(account)) or _is_supplier_liability(account) or (_is_input_vat(account) and _debited(line))
    for line in lines
    for account in (line["account_number"],)
  )


def moves_only_between_own_accounts(lines: Sequence[Line]) -> bool:
  """movesOnlyBetweenOwnAccounts: whether a verifikat only moves money between the company's own cash accounts (BAS 19xx):
  one is debited, another credited, and nothing else is booked beyond what the move itself leaves (the bank's charge or
  an exchange difference). The bank statement shows both ends, so it is the underlag. A payment provider's balance
  (Stripe's on 1686), a card or the skattekonto is no 19xx account, so a move to or from one is not this. Kvittojakten
  reads it."""
  debited: set[str] = set()
  credited: set[str] = set()
  for line in lines:
    account = line["account_number"]
    if is_cash_ledger(account):
      (debited if _debited(line) else credited).add(account)
    elif not _is_money_movement_charge(account) and not _is_exchange_gain(account):
      return False
  return any(source != into for into in debited for source in credited)


def invoice_settled(lines: Sequence[Line]) -> InvoiceSide | None:
  """invoiceSettled: which invoice a verifikat pays off, from what it books: a payment of a supplier invoice debits
  leverantörsskulder, a payment of a customer invoice credits kundfordringar. None for anything else."""
  if _sum(lines, _is_supplier_liability, "debit") > 0:
    return "supplier"
  if _sum(lines, _is_customer_receivable, "credit") > 0:
    return "customer"
  return None


def registers_invoice(lines: Sequence[Line], side: InvoiceSide) -> bool:
  """registersInvoice: whether a verifikat registers an invoice of that side: it credits leverantörsskulder, or debits
  kundfordringar."""
  return _sum(lines, _is_supplier_liability, "credit") > 0 if side == "supplier" else _sum(lines, _is_customer_receivable, "debit") > 0


def check_voucher_plausibility(lines: Sequence[Line]) -> list[dict[str, Any]]:
  """checkVoucherPlausibility: the warnings a verifikat's own lines raise ({code, message_sv, message_en, details})."""
  warnings: list[dict[str, Any]] = []

  domestic_input_vat = _sum(lines, lambda a: _is_input_vat(a) and not _is_reverse_charge_input_vat(a), "net_debit")
  reverse_charge_input_vat = _sum(lines, _is_reverse_charge_input_vat, "net_debit")
  domestic_output_vat = _sum(lines, _is_domestic_output_vat, "net_credit")
  domestic_output_vat_debit = _sum(lines, _is_domestic_output_vat, "debit")
  reverse_charge_output_credit = _sum(lines, _is_reverse_charge_output_vat, "credit")
  reverse_charge_output_debit = _sum(lines, _is_reverse_charge_output_vat, "debit")
  import_output_vat = _sum(lines, _is_import_output_vat, "net_credit")
  cost_base = _sum(lines, _is_cost_base, "net_debit")
  revenue_base = _sum(lines, _is_revenue, "net_credit")
  revenue_proper_credit = _sum(lines, _is_revenue_proper, "credit")
  revenue_proper_debit = _sum(lines, _is_revenue_proper, "debit")
  # Öresutjämning (3740) rides on purchases too, so a sale is a 30-36xx or 38-39xx line.
  has_revenue_line = any(_is_revenue_proper(line["account_number"]) for line in lines)
  receivable_credit = _sum(lines, _is_receivable, "credit")
  supplier_liability_credit = _sum(lines, _is_supplier_liability, "credit")
  has_reverse_charge_or_import = any(
    _is_reverse_charge_output_vat(account) or _is_import_output_vat(account) or _is_reverse_charge_input_vat(account)
    for account in (line["account_number"] for line in lines)
  )

  if (
    not has_reverse_charge_or_import
    and domestic_input_vat > 0
    and cost_base > 0
    and domestic_input_vat > net_vat(cost_base, _MAX_VAT_RATE) + _RATIO_TOLERANCE_KR
  ):
    share = _percent(domestic_input_vat, cost_base)
    warnings.append(
      {
        "code": "INPUT_VAT_ABOVE_RATE",
        "message_sv": f"Ingående moms {_kr(domestic_input_vat)} är {js_number(share)} % av kostnaden {_kr(cost_base)}. "
        + "Moms är högst 25 % av det den gäller: stäm av beloppet mot underlaget.",
        "message_en": f"Input VAT {_kr(domestic_input_vat)} is {js_number(share)} % of the cost {_kr(cost_base)}. "
        + "VAT is at most 25 % of what it applies to: check the amount against the underlag.",
        "details": {"input_vat": from_double(domestic_input_vat), "cost_base": from_double(cost_base), "share_percent": from_double(share)},
      }
    )

  if domestic_output_vat > 0 and revenue_base > 0 and domestic_output_vat > net_vat(revenue_base, _MAX_VAT_RATE) + _RATIO_TOLERANCE_KR:
    share = _percent(domestic_output_vat, revenue_base)
    warnings.append(
      {
        "code": "OUTPUT_VAT_ABOVE_RATE",
        "message_sv": f"Utgående moms {_kr(domestic_output_vat)} är {js_number(share)} % av försäljningen {_kr(revenue_base)}. "
        + "Moms är högst 25 % av beskattningsunderlaget: är momsen räknad på beloppet inklusive moms?",
        "message_en": f"Output VAT {_kr(domestic_output_vat)} is {js_number(share)} % of the sales {_kr(revenue_base)}. "
        + "VAT is at most 25 % of the taxable amount: was it computed on the amount including VAT?",
        "details": {"output_vat": from_double(domestic_output_vat), "revenue_base": from_double(revenue_base), "share_percent": from_double(share)},
      }
    )

  # A purchase (a cost, no sale) whose VAT sits in debet on an utgående-moms account. A bad-debt write-off has the same
  # lines but credits the receivable, so it stays out.
  if domestic_output_vat_debit > 0 and cost_base > 0 and not has_revenue_line and receivable_credit == 0:
    accounts = _accounts_where(lines, lambda line: _is_domestic_output_vat(line["account_number"]) and _debited(line))
    names = ", ".join(accounts)
    warnings.append(
      {
        "code": "INPUT_VAT_ON_OUTPUT_ACCOUNT",
        "message_sv": f"Momsen på ett inköp är bokförd i debet på {names} (utgående moms). "
        + "Ingående moms på ett inköp bokförs på 2641 och redovisas i ruta 48.",
        "message_en": f"The VAT on a purchase is debited to {names} (output VAT). Input VAT on a purchase goes on 2641 and is reported in box 48.",
        "details": {"accounts": accounts, "amount": from_double(domestic_output_vat_debit)},
      }
    )

  output_accounts = _accounts_where(lines, lambda line: _is_reverse_charge_output_vat(line["account_number"]))
  output_names = ", ".join(output_accounts)
  if reverse_charge_output_debit > 0 and cost_base > 0 and reverse_charge_input_vat <= 0:
    warnings.append(
      {
        "code": "REVERSE_CHARGE_ONE_SIDED",
        "message_sv": f"Omvänd moms är bokförd i debet på {output_names} utan ingående moms. Vid ett inköp med omvänd betalningsskyldighet "
        + f"krediteras {output_names} och 2645 (eller 2647) debiteras med samma belopp.",
        "message_en": f"Reverse-charge VAT is debited to {output_names} with no input VAT. A reverse-charge purchase credits {output_names} "
        + "and debits 2645 (or 2647) with the same amount.",
        "details": {"variant": "output_debited", "accounts": output_accounts, "amount": from_double(reverse_charge_output_debit)},
      }
    )
  elif reverse_charge_output_credit > 0 and reverse_charge_input_vat + domestic_input_vat <= 0:
    warnings.append(
      {
        "code": "REVERSE_CHARGE_ONE_SIDED",
        "message_sv": f"Utgående moms med omvänd betalningsskyldighet ({output_names}) har ingen ingående moms i samma verifikation. "
        + "Har företaget avdragsrätt ska 2645 (eller 2647) debiteras med samma belopp.",
        "message_en": f"Reverse-charge output VAT ({output_names}) has no input VAT in the same voucher. "
        + "A company with deduction right debits 2645 (or 2647) with the same amount.",
        "details": {"variant": "output_without_input", "accounts": output_accounts, "amount": from_double(reverse_charge_output_credit)},
      }
    )
  elif reverse_charge_input_vat > 0 and reverse_charge_output_credit <= 0 and import_output_vat <= 0:
    warnings.append(
      {
        "code": "REVERSE_CHARGE_ONE_SIDED",
        "message_sv": "Beräknad ingående moms (2645/2647) är bokförd utan utgående moms med omvänd betalningsskyldighet. "
        + "Avdraget förutsätter att samma belopp redovisas som utgående moms på 2614, 2624 eller 2634.",
        "message_en": "Calculated input VAT (2645/2647) is booked with no reverse-charge output VAT. "
        + "The deduction requires the same amount as output VAT on 2614, 2624 or 2634.",
        "details": {"variant": "input_without_output", "amount": from_double(reverse_charge_input_vat)},
      }
    )

  # A revenue account debited where nothing is sold and the voucher claims input VAT or owes a supplier: a purchase booked
  # as negative revenue. Refunds and credit notes reverse output VAT or credit 1510 instead, and a reclass between revenue
  # accounts credits revenue, so all three stay out.
  if revenue_proper_debit > 0 and revenue_proper_credit == 0 and (domestic_input_vat + reverse_charge_input_vat > 0 or supplier_liability_credit > 0):
    accounts = _accounts_where(lines, lambda line: _is_revenue_proper(line["account_number"]) and _debited(line))
    names = ", ".join(accounts)
    warnings.append(
      {
        "code": "REVENUE_DEBITED_IN_PURCHASE",
        "message_sv": f"Intäktskontot {names} debiteras i en verifikation med ingående moms eller leverantörsskuld, alltså ett inköp. "
        + "Ett inköp bokförs på ett kostnadskonto (klass 4-7), inte som minskad intäkt.",
        "message_en": f"Revenue account {names} is debited in a voucher with input VAT or a supplier liability, which is a purchase. "
        + "A purchase goes on a cost account (classes 4-7), not as reduced revenue.",
        "details": {"accounts": accounts, "amount": from_double(revenue_proper_debit)},
      }
    )

  return warnings
