"""Shared primitives of lib/api/schemas.ts (its "Shared primitives" section)."""

from collections.abc import Callable, Iterable
from typing import Annotated, Any

from pydantic import WrapValidator

from api.bookkeeping.service import count_calendar_months
from api.common.invariants.zod import AccountNumberSchema, IsoDateSchema, SaneIsoDateSchema
from api.common.zod import (
  UNDEFINED,
  OneOf,
  RefineCtx,
  ZMoney,
  ZString,
  email,
  gt,
  gte,
  js_trim,
  lt,
  max_len,
  refine,
  regex,
  trim,
  union_branch,
  uuid,
  zod_issue,
)
from api.invoices.service import INVOICE_POSTING_ACCOUNT_REGEX, MAX_INVOICE_EMAIL_COPY_RECIPIENTS, is_invoice_line_posting_account

type Uuid = Annotated[ZString, uuid()]
type IsoDate = IsoDateSchema
type SaneIsoDate = SaneIsoDateSchema
type AccountNumber = AccountNumberSchema
type NonNegativeAmount = Annotated[ZMoney, gte(0)]


def _same(value: Any, option: Any) -> bool:
  # JS ===: true is not 1, "1" is not 1, 6.0 is 6.
  if isinstance(value, bool) or isinstance(option, bool) or isinstance(value, str) != isinstance(option, str):
    return type(value) is type(option) and value == option
  return value == option


def one_of(options: Iterable[Any], message: str | Callable[[Any], str] = "Invalid input", code: str = "invalid_union") -> OneOf:
  """z.union([z.literal(a), z.literal(b), ...]): every option failing is Zod's invalid_union "Invalid input" (or the
  union's own `error`). z.enum/z.literal with `{ error }` pass code "invalid_value". A missing key or a wrong type
  gets the same issue (api.common.zod.issues_of reads it off the OneOf). An `error: (issue) => ...` function is a
  callable of the input (UNDEFINED for a missing key)."""
  values = tuple(options)
  message_of = message if callable(message) else (lambda _value: message)

  def check(value: Any) -> Any:
    for option in values:
      if _same(value, option):
        return option
    raise zod_issue(code, message_of(value))

  return OneOf(check, values, message_of(UNDEFINED), code)


def literal_or(predicate: Callable[[Any], Any], literal: Any = "") -> Callable[[Any], Any]:
  """A field validator for z.union([<schema>, z.literal(literal)]): the literal passes as itself, anything else
  goes through `predicate` (which raises the schema's own issue, as Zod surfaces the one non-aborted branch)."""

  @union_branch
  def check(value: Any) -> Any:
    if value == literal and type(value) is type(literal):
      return value
    return predicate(value)

  return check


def is_single_sided_line(line: Any) -> bool:
  """A journal line carries exactly one side (issue #2551)."""
  debit = getattr(line, "debit_amount", None) if not isinstance(line, dict) else line.get("debit_amount")
  credit = getattr(line, "credit_amount", None) if not isinstance(line, dict) else line.get("credit_amount")
  return not ((debit or 0) > 0 and (credit or 0) > 0)


SINGLE_SIDED_LINE_MESSAGE = "En verifikationsrad kan inte ha både debet och kredit nollskilda."

# SEK per one unit of a foreign currency; mirrors the `rate > 0 AND rate < 100000` CHECKs.
type ExchangeRate = Annotated[
  ZMoney,
  gt(0, "Växelkursen måste vara större än 0"),
  lt(
    100000,
    "Växelkursen måste vara mindre än 100 000. Ange kursen per 1 enhet av valutan, till exempel 11,45 för EUR, inte fakturans belopp.",
  ),
]

type InvoiceEmailAddress = Annotated[ZString, trim(), email("Ange en giltig e-postadress"), max_len(254, "E-postadressen får vara max 254 tecken")]
type InvoiceEmailAddressList = Annotated[
  list[InvoiceEmailAddress],
  max_len(MAX_INVOICE_EMAIL_COPY_RECIPIENTS, f"Högst {MAX_INVOICE_EMAIL_COPY_RECIPIENTS} kopiemottagare är tillåtna"),
]

# Article posting account: an asset, liability/equity, or revenue account.
type InvoicePostingAccount = Annotated[ZString, regex(INVOICE_POSTING_ACCOUNT_REGEX, "Posting account must be a 4-digit BAS class 1-3 account")]

# Invoice-line posting account: class 1-3 or an interest income account (PH 246).
type InvoiceLinePostingAccount = Annotated[
  ZString,
  refine(
    is_invoice_line_posting_account,
    "Posting account must be a 4-digit BAS class 1-3 account or an interest income account (825x, 826x, 831x, 836x)",
  ),
]

# Swedish VAT rate as an integer percent.
type VatRatePercent = Annotated[int, one_of((0, 6, 12, 25))]

# Swedish VAT rate as a decimal fraction (the supplier-invoice convention, issue #310).
type VatRateDecimal = Annotated[float, one_of((0, 0.06, 0.12, 0.25), "vat_rate is a decimal fraction: 0, 0.06, 0.12 or 0.25 (not percent)")]

type TimeString = Annotated[ZString, regex(r"^\d{2}:\d{2}(:\d{2})?$", "Expected HH:MM or HH:MM:SS time format")]

# Periodisering of a cost: förutbetalda kostnader live on 17xx, upplupna kostnader (months before the invoice month)
# on 29xx. Of revenue: förutbetalda intäkter on 29xx, upplupna intäkter on 17xx.
type ExpenseAccrualAccount = Annotated[
  ZString, regex(r"^(17|29)\d{2}$", "Balanskonto för periodiserad kostnad måste vara ett 17xx-konto (förutbetald) eller 29xx-konto (upplupen)")
]
type RevenueAccrualAccount = Annotated[
  ZString, regex(r"^(17|29)\d{2}$", "Balanskonto för periodiserad intäkt måste vara ett 29xx-konto (förutbetald) eller 17xx-konto (upplupen)")
]


def validate_accrual_period(start: str | None, end: str | None, ctx: RefineCtx) -> None:
  """Shared periodisering period rules for invoice line items: both dates or neither, end after start, and a 1-120
  calendar month span. A period only in the invoice month is refused where the invoice date is known."""
  if not start and not end:
    return
  if not start or not end:
    ctx.add("Ange både periodens start och slut för periodisering", ["accrual_period_start"])
    return
  if end < start:
    ctx.add("Periodens slut måste vara efter dess start", ["accrual_period_end"])
    return
  months = count_calendar_months(start, end)
  if months > 120:
    ctx.add("Periodisering kan omfatta högst 120 månader", ["accrual_period_end"])


def _blank(value: Any) -> bool:
  return isinstance(value, str) and js_trim(value) == ""


def empty_as_undefined() -> WrapValidator:
  """emptyStringAsUndefined(inner): z.preprocess('' or whitespace -> undefined, inner.optional()). Goes last in
  the Annotated so it wraps the inner schema's checks."""
  return WrapValidator(lambda v, handler: UNDEFINED if _blank(v) else handler(v))


def empty_as_null() -> WrapValidator:
  """emptyStringAsNull(inner): '' or whitespace -> null (an update clears the column)."""
  return WrapValidator(lambda v, handler: None if _blank(v) else handler(v))


def set_field(model: Any, name: str, value: Any) -> None:
  """Assign in a transform: UNDEFINED drops the key from the output, anything else sets it."""
  if value is UNDEFINED:
    object.__setattr__(model, name, None)
    model.model_fields_set.discard(name)
  else:
    object.__setattr__(model, name, value)
    model.model_fields_set.add(name)


def has_any_value(model: Any) -> bool:
  """Object.values(data).some(v => v !== undefined): a key the caller sent, even as null."""
  return bool(model.model_fields_set)
