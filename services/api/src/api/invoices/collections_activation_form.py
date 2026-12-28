"""Port of src/lib/collections/activation-form.ts: the activation form for collections (settings page), shared by the browser
and the routes: the request schemas, the validation rules behind them, and
the payout choices derived from the company's bank accounts.

Validation answers an error KEY per field (settings_collections.error_*), never a sentence, so the browser words it in the
viewer's language and the route's zod issues carry the same key as their message. The step validators take a parsed body or a
camelCase mapping.
"""

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal

from api.common.invariants.account_number import is_account_number
from api.common.invariants.iso_date import is_sane_date_string
from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZInt,
  ZMoney,
  ZodModel,
  ZString,
  ZTrue,
  gte,
  js_trim,
  lte,
  max_len,
  min_len,
  transform,
  trim,
  uuid,
  zod_refine,
)
from api.money import Number, to_double
from api.payment_files.luhn import format_bankgiro_number, format_plusgiro_number

type PayoutKind = Literal["bankgiro", "plusgiro", "bank_account"]
type LadderMode = Literal["off", "staged"]
type StartStep = Literal["reminder", "collection"]

type ActivationErrorKey = Literal[
  "required",
  "invalid_email",
  "invalid_postal_code",
  "invalid_vat_number",
  "invalid_amount",
  "invalid_percent",
  "invalid_date",
  "date_in_future",
  "too_long",
  "answer_required",
  "invalid_clearing_account",
  "invalid_payout_account",
  "same_account",
  "account_not_in_chart",
  "clearing_account_in_use",
]
type FieldErrors = dict[str, ActivationErrorKey]

# ── Rules ────────────────────────────────────────────────────────────────────────────────────────────────────

_EMAIL = js_re(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
# Swedish postal code: five digits, optionally "123 45".
_POSTAL_CODE = js_re(r"^\d{3} ?\d{2}$")
# SE + ten-digit org number + "01".
_VAT_NUMBER = js_re(r"^SE\d{12}$")
_TWO_DECIMALS = js_re(r"^\d+(\.\d{1,2})?$")
_VAT_SEPARATORS = js_re(r"[\s-]")
_NOT_DIGITS = js_re(r"\D")
# Bank accounts only (BAS 1920-1999): a payout never lands in a till or a PSP clearing account.
_BANK_LEDGER_ACCOUNT = js_re(r"^19[2-9]\d$")


def _length(value: str) -> int:
  return len(value.encode("utf-16-le", errors="surrogatepass")) // 2


def is_email(value: str) -> bool:
  return _length(value) <= 254 and _EMAIL.search(value) is not None


def is_swedish_postal_code(value: str) -> bool:
  return _POSTAL_CODE.search(js_trim(value)) is not None


def normalize_vat_number(value: str) -> str:
  return _VAT_SEPARATORS.sub("", value).upper()


def is_swedish_vat_number(value: str) -> bool:
  return _VAT_NUMBER.search(normalize_vat_number(value)) is not None


def past_date_error(value: str, today: str) -> ActivationErrorKey | None:
  """A date someone states as already in force: a real date, not after today."""
  if not is_sane_date_string(value):
    return "invalid_date"
  return "date_in_future" if value > today else None


def _has_two_decimals(value: float) -> bool:
  return _TWO_DECIMALS.search(js_number(value)) is not None


def is_amount(value: Number, maximum: int = 1_000_000_000) -> bool:
  """An amount typed as kronor, at most two decimals."""
  number = to_double(value)
  return math.isfinite(number) and 0 <= number <= maximum and _has_two_decimals(number)


# ── Payout choices ───────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PayoutOption:
  """`number` is what is sent: digits, with one hyphen between clearing and account number. `ledger_account` is the BAS account
  the payout lands on (collection_connections.payout_account)."""

  cash_account_id: str
  kind: PayoutKind
  number: str
  ledger_account: str
  account_name: str | None


def _digits(value: str | None) -> str:
  return _NOT_DIGITS.sub("", value or "")


def payout_options(accounts: Iterable[Any]) -> list[PayoutOption]:
  """Every number a payout could be made to, per enabled cash_accounts row (or mapping), in the order bankgiro, plusgiro, bank
  account. A number shorter than five digits cannot be sent and is left out."""
  options: list[PayoutOption] = []
  for account in accounts:
    ledger_account: str = _get(account, "ledger_account")
    if not _get(account, "enabled") or _BANK_LEDGER_ACCOUNT.search(ledger_account) is None:
      continue
    bankgiro, plusgiro = _digits(_get(account, "bankgiro")), _digits(_get(account, "plusgiro"))
    clearing, number = _digits(_get(account, "clearing_number")), _digits(_get(account, "account_number"))
    numbers: list[tuple[PayoutKind, str]] = []
    if 7 <= len(bankgiro) <= 8:
      numbers.append(("bankgiro", bankgiro))
    if 5 <= len(plusgiro) <= 8:
      numbers.append(("plusgiro", plusgiro))
    if 4 <= len(clearing) <= 5 and number and len(clearing) + len(number) <= 33:
      numbers.append(("bank_account", f"{clearing}-{number}"))
    options.extend(PayoutOption(str(_get(account, "id")), kind, value, ledger_account, _get(account, "name")) for kind, value in numbers)
  return options


def payout_number_text(kind: PayoutKind, number: str) -> str:
  """A payout number as the rest of the app shows it: a bankgiro or plusgiro with its hyphen (5555-1238, 4567-4), a bank account
  as clearing-account. The option keeps the bare digits it is sent with."""
  if kind == "bankgiro":
    return format_bankgiro_number(number)
  if kind == "plusgiro":
    return format_plusgiro_number(number)
  return number


def kyc_description_shown(answer: bool | None) -> bool:
  """A know-your-customer question's "Beskriv" box shows only after the answer Ja."""
  return answer is True


def find_payout_option(options: Iterable[PayoutOption], *, cash_account_id: str, kind: PayoutKind) -> PayoutOption | None:
  return next((o for o in options if o.cash_account_id == cash_account_id and o.kind == kind), None)


# ── Step validation (browser and route) ──────────────────────────────────────────────────────────────────────

_KYC_QUESTIONS = (("invoicesAbroad", "invoicesAbroadDescription"), ("pep", "pepDescription"), ("sanctions", "sanctionsDescription"))


def _get(value: Any, key: str) -> Any:
  return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)


def _blank(value: str | None) -> bool:
  return not value or not js_trim(value)


def _text_error(value: str | None, maximum: int) -> ActivationErrorKey | None:
  if not value or not js_trim(value):
    return "required"
  return "too_long" if _length(js_trim(value)) > maximum else None


def _errors(*fields: tuple[str, ActivationErrorKey | None]) -> FieldErrors:
  return {name: key for name, key in fields if key is not None}


def validate_company_step(company: Any) -> FieldErrors:
  postal_code, address, phone, vat_number = (_get(company, k) for k in ("postalCode", "email", "phone", "vatNumber"))
  postal_error: ActivationErrorKey | None = "required" if _blank(postal_code) else None if is_swedish_postal_code(postal_code) else "invalid_postal_code"
  email_error: ActivationErrorKey | None = "required" if _blank(address) else None if is_email(js_trim(address)) else "invalid_email"
  vat_error: ActivationErrorKey | None = None
  if _get(company, "vatRegistered"):
    vat_error = "required" if _blank(vat_number) else None if is_swedish_vat_number(vat_number) else "invalid_vat_number"
  return _errors(
    ("name", _text_error(_get(company, "name"), 100)),
    ("addressLine1", _text_error(_get(company, "addressLine1"), 100)),
    ("addressLine2", "too_long" if _length(_get(company, "addressLine2") or "") > 100 else None),
    ("postalCode", postal_error),
    ("city", _text_error(_get(company, "city"), 60)),
    ("email", email_error),
    ("phone", "too_long" if _length(js_trim(phone or "")) > 30 else None),
    ("vatNumber", vat_error),
    ("payout", None if _get(company, "payout") else "required"),
  )


def validate_kyc_step(kyc: Any) -> FieldErrors:
  """The know-your-customer answers. A yes/no question is None until the admin has answered it: a declaration to the provider
  under the anti-money-laundering rules is never sent with an answer nobody gave."""
  errors: FieldErrors = {}
  length = _length(js_trim(_get(kyc, "businessDescription")))
  if length < 2:
    errors["businessDescription"] = "required"
  elif length > 500:
    errors["businessDescription"] = "too_long"
  for flag, description in _KYC_QUESTIONS:
    answer, text = _get(kyc, flag), _get(kyc, description) or ""
    if answer is None:
      errors[flag] = "answer_required"
    if answer is True and _blank(text):
      errors[description] = "required"
    elif _length(text) > 500:
      errors[description] = "too_long"
  return errors


def validate_rules_step(rules: Any, *, today: str, require_ladder_choice: bool) -> FieldErrors:
  errors: FieldErrors = {}
  if not is_amount(_get(rules, "minimumAmount")):
    errors["minimumAmount"] = "invalid_amount"
  fee_since = _get(rules, "reminderFeeTermsSince")
  if fee_since is not None and (error := past_date_error(fee_since, today)):
    errors["reminderFeeTermsSince"] = error
  interest = _get(rules, "lateInterest")
  if interest is not None:
    percent = to_double(_get(interest, "percent"))
    if not (math.isfinite(percent) and 0 < percent <= 100 and _has_two_decimals(percent)):
      errors["lateInterestPercent"] = "invalid_percent"
    if error := past_date_error(_get(interest, "agreedSince"), today):
      errors["lateInterestAgreedSince"] = error
  if require_ladder_choice and _get(rules, "ladderMode") is None:
    errors["ladderMode"] = "required"
  return errors


# ── Request schemas (routes) ─────────────────────────────────────────────────────────────────────────────────

type _Version = Annotated[ZString, trim(), min_len(1), max_len(64)]
type _Description = Annotated[ZString, max_len(1000)]


def _text_or_null(value: str | None) -> str | None:
  return js_trim(value or "") or None


class ConsentBodySchema(ZodModel):
  """`termsVersion`: the terms version the admin read (the catalogue's)."""

  termsVersion: _Version
  dpaVersion: _Version | None
  acceptTerms: ZTrue
  acceptDataSharing: ZTrue


class PayoutChoiceSchema(ZodModel):
  cashAccountId: Annotated[ZString, uuid()]
  kind: PayoutKind


class CompanyStepSchema(ZodModel):
  name: Annotated[ZString, max_len(200)]
  addressLine1: Annotated[ZString, max_len(200)]
  addressLine2: Annotated[ZString, max_len(200)] | None
  postalCode: Annotated[ZString, max_len(20)]
  city: Annotated[ZString, max_len(100)]
  email: Annotated[ZString, max_len(254)]
  phone: Annotated[ZString, max_len(60)] | None
  vatRegistered: ZBool
  vatNumber: Annotated[ZString, max_len(40)] | None
  payout: PayoutChoiceSchema | None


class KycStepSchema(ZodModel):
  """A null answer is not answered yet, refused below with 'answer_required'."""

  businessDescription: _Description
  invoicesAbroad: ZBool | None
  invoicesAbroadDescription: Annotated[_Description | None, transform(_text_or_null)]
  pep: ZBool | None
  pepDescription: Annotated[_Description | None, transform(_text_or_null)]
  sanctions: ZBool | None
  sanctionsDescription: Annotated[_Description | None, transform(_text_or_null)]

  @zod_refine
  def _answers(self) -> "KycStepSchema":
    ctx = RefineCtx()
    for name, key in validate_kyc_step(self).items():
      ctx.add(key, [name])
    ctx.done()
    return self


class LateInterestSchema(ZodModel):
  percent: ZMoney
  agreedSince: Annotated[ZString, max_len(10)]


class RulesStepSchema(ZodModel):
  minimumAmount: ZMoney
  defaultStartStep: StartStep
  reminderFeeTermsSince: Annotated[ZString, max_len(10)] | None
  lateInterest: LateInterestSchema | None
  ladderMode: LadderMode | None


class OnboardingBodySchema(ZodModel):
  company: CompanyStepSchema
  kyc: KycStepSchema
  rules: RulesStepSchema


class TermsBodySchema(ZodModel):
  termsVersion: _Version
  accept: ZTrue


class SignatureBodySchema(ZodModel):
  """`sendToSigner` true: the provider mails the signing link to signerEmail; false: the admin signs now in a new tab.
  `language`: the signing page's, the viewer's."""

  sendToSigner: ZBool
  signerEmail: Annotated[ZString, trim(), max_len(254)] | None
  language: Literal["sv", "en"] = "sv"

  @zod_refine
  def _signer(self) -> "SignatureBodySchema":
    ctx = RefineCtx()
    if self.sendToSigner and not (self.signerEmail and is_email(self.signerEmail)):
      ctx.add("invalid_email" if self.signerEmail else "required", ["signerEmail"])
    ctx.done()
    return self


class SettingsPatchSchema(ZodModel):
  """PATCH /settings/collections: the rules a live connection may change. Every key optional, at least one.

  `clearingAccount`: where the money the provider received for the company waits until the payout (default 1689).
  `payoutAccount`: the bank account the provider's payouts arrive on (19xx). `ladderMode`: the daily batch ('staged') or none
  ('off'). `ladderDaysAfterDue`: how many days after the due date an invoice joins the daily batch."""

  minimumAmount: ZMoney = OMIT
  defaultStartStep: StartStep = OMIT
  reminderFeeTermsSince: Annotated[ZString, max_len(10)] | None = None
  lateInterest: LateInterestSchema | None = None
  distributionEnabled: ZBool = OMIT
  clearingAccount: Annotated[ZString, trim(), max_len(4)] = OMIT
  payoutAccount: Annotated[ZString, trim(), max_len(4)] = OMIT
  autoBookCollectedPayments: ZBool = OMIT
  autoBookSettlements: ZBool = OMIT
  ladderMode: LadderMode = OMIT
  ladderDaysAfterDue: Annotated[ZInt, gte(1), lte(60)] = OMIT

  @zod_refine
  def _at_least_one(self) -> "SettingsPatchSchema":
    ctx = RefineCtx()
    if not self.model_fields_set:
      ctx.add("required")
    ctx.done()
    return self


def validate_booking_accounts(*, clearing_account: str, payout_account: str) -> FieldErrors:
  """The booking accounts of a connection (BAS class 1): the clearing account is a receivable on the provider (1000 to 1899,
  default 1689 "övriga kortfristiga fordringar"), the payout account a cash or bank account (19xx, where the payout's bank row
  lands), and the two are different. Whether the chart holds them is checked by the service."""
  errors: FieldErrors = {}
  if not is_account_number(clearing_account) or not clearing_account.startswith("1") or clearing_account.startswith("19"):
    errors["clearingAccount"] = "invalid_clearing_account"
  if not is_account_number(payout_account) or not payout_account.startswith("19"):
    errors["payoutAccount"] = "invalid_payout_account"
  if not errors and clearing_account == payout_account:
    errors["payoutAccount"] = "same_account"
  return errors


# ── One-screen activation ────────────────────────────────────────────────────────────────────────────────────

DEFAULT_MINIMUM_AMOUNT = Decimal(100)
"""The lowest amount a new connection hands over, in kronor (editable under Regler)."""


def default_activation_rules(ladder_offered: bool) -> dict[str, Any]:
  """The rules a new connection starts with, so activation asks only what the law and the provider require (terms and personal
  data, the company, know your customer): approval before an inkassokrav and before Kronofogden (locked on, not part of the
  request), a reminder as the first step, a minimum of 100 kr, no reminder fee date or agreed interest, and the morning
  proposals on where the installation offers them. Every one is editable under Regler once the connection is active."""
  return {
    "minimumAmount": DEFAULT_MINIMUM_AMOUNT,
    "defaultStartStep": "reminder",
    "reminderFeeTermsSince": None,
    "lateInterest": None,
    "ladderMode": "staged" if ladder_offered else "off",
  }


def activation_requests(connected: bool) -> list[Literal["consent", "onboarding"]]:
  """The requests "Skicka ansökan" sends, in order. Consent comes first while the connection does not exist yet, so nothing about
  the company leaves the app before an owner or admin has agreed to the provider's terms and the data sharing."""
  return ["onboarding"] if connected else ["consent", "onboarding"]


def activation_can_submit(*, connected: bool, accept_terms: bool, accept_data_sharing: bool, payout_options: int) -> bool:
  """Whether "Skicka ansökan" may be pressed: both consents given (or given before), and somewhere for payouts to land."""
  if payout_options == 0:
    return False
  return connected or (accept_terms and accept_data_sharing)
