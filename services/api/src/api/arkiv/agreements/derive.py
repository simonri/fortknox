"""What an extracted agreement implies (port of src/lib/arkiv/agreements/derive.ts), computed from the settled fields only. A
field the two readings disagreed on, or that a check rejected, stays out: the schedule that needs it waits for a person
instead of guessing. Nothing here touches the database.

The loan arithmetic runs on doubles, as Accounted's did, rounds with round_ore_double and leaves as Decimal."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final, Literal

from api.arkiv.agreements.dates import monthly_series
from api.common.dates import add_days_iso, add_months_iso
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.documents.extract.fields import Payload, is_number
from api.money import from_double, js_math_round, round_ore_double, to_double

HORIZON_PAST_DAYS: Final = 60
"""How far back the schedule reaches, so a payment that just arrived can be matched."""
HORIZON_FUTURE_MONTHS: Final = 12

type AgreementKind = Literal["rental", "lease", "loan", "subscription", "insurance", "employment", "shareholder", "investment", "customer", "other"]
type Period = Literal["monthly", "quarterly", "yearly", "one_time"]
type ObligationKind = Literal["payment", "deposit", "first_payment", "residual", "amortisation", "interest"]

_KIND_BY_SCHEMA: Final[dict[str, AgreementKind]] = {
  "agreement.rental": "rental",
  "agreement.lease": "lease",
  "agreement.loan": "loan",
  "agreement.subscription": "subscription",
  "agreement.insurance": "insurance",
  "agreement.employment": "employment",
  "agreement.shareholder": "shareholder",
  "agreement.investment": "investment",
  "agreement.customer": "customer",
  "agreement.other": "other",
}


def agreement_kind_for(schema_type: str | None) -> AgreementKind | None:
  """The agreement kind an extraction schema derives, None for a schema that is not an agreement."""
  return _KIND_BY_SCHEMA.get(schema_type) if schema_type else None


@dataclass(frozen=True, slots=True)
class DraftCounterparty:
  name: str | None = None
  org_number: str | None = None
  # A name the readings did not settle. Shown in a title or as counterparty text, never cited, never a party.
  hint: str | None = None

  @property
  def shown(self) -> str | None:
    """What to call the counterparty in a title: the settled name, else the hint."""
    return self.name if self.name is not None else self.hint


@dataclass(slots=True)
class AgreementDraft:
  kind: AgreementKind
  title: str
  counterparty: DraftCounterparty
  starts_on: str | None = None
  ends_on: str | None = None
  notice_months: int | float | None = None
  renewal_terms: str | None = None
  amount: Decimal | None = None
  currency: str = "SEK"
  period: Period | None = None
  principal: Decimal | None = None
  interest_rate: Decimal | None = None
  # Where each value used stands in the document: `{page, quote}` by field.
  sources: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ObligationDraft:
  kind: ObligationKind
  due_on: str
  amount: Decimal
  currency: str
  # Computed from other values rather than printed.
  estimate: bool
  fields: list[str]
  # Money leaving the company or arriving, as with a customer's fee.
  direction: Literal["out", "in"] = "out"


@dataclass(frozen=True, slots=True)
class DeadlineDraft:
  key: Literal["notice", "end", "maturity", "amortisation_start", "closing"]
  title: str
  due_on: str
  priority: Literal["important", "normal"]
  fields: list[str]


@dataclass(slots=True)
class Derivation:
  agreement: AgreementDraft
  obligations: list[ObligationDraft]
  deadlines: list[DeadlineDraft]
  # Fields a schedule needed that are missing or under review.
  waiting_on: list[str]


@dataclass(frozen=True, slots=True)
class _Window:
  from_: str
  to: str

  def __contains__(self, iso: str) -> bool:
    return self.from_ <= iso <= self.to


_PERIOD_MONTHS: Final[dict[str, int]] = {"monthly": 1, "quarterly": 3, "yearly": 12}
_ISO_DATE = js_re(ISO_DATE_RE)


class _SettledRecord:
  """Reads settled values out of a payload and remembers which fields were used."""

  def __init__(self, payload: Payload, review_fields: Sequence[str]) -> None:
    self._payload = payload
    self._review_fields = review_fields
    self._waiting_on: set[str] = set()
    self.sources: dict[str, dict[str, Any]] = {}

  def _settled(self, name: str) -> Any:
    stored = self._payload.get(name)
    if not stored or stored.get("normalized") is None or name in self._review_fields:
      if stored and stored.get("value") is not None:
        self._waiting_on.add(name)
      return None
    self.sources[name] = {"page": stored.get("page"), "quote": stored.get("quote")}
    return stored["normalized"]

  def text(self, name: str) -> str | None:
    value = self._settled(name)
    return value if isinstance(value, str) else None

  def number(self, name: str) -> float | None:
    value = self._settled(name)
    return to_double(value) if is_number(value) else None

  def date(self, name: str) -> str | None:
    value = self._settled(name)
    return value if isinstance(value, str) and _ISO_DATE.search(value) else None

  def hint(self, name: str) -> str | None:
    """A reading the record could not settle, as a hint for a name: shown, never cited, never in a schedule. A lender whose
    name is under review is still better shown by that name than by nothing."""
    stored: Mapping[str, Any] = self._payload.get(name) or {}
    value = stored.get("normalized")
    if value is None:
      value = stored.get("value")
    return (js_trim(value) or None) if isinstance(value, str) else None

  def missing(self, *names: str) -> list[str]:
    """The fields a schedule needed but could not use, in field order."""
    return [n for n in names if n in self._waiting_on or (self._payload.get(n) or {}).get("normalized") is None]


def derive_agreement(*, schema_type: str, payload: Payload, review_fields: Sequence[str], today: str) -> Derivation | None:
  kind = agreement_kind_for(schema_type)
  if kind is None:
    return None
  record = _SettledRecord(payload, review_fields)
  window = _Window(add_days_iso(today, -HORIZON_PAST_DAYS), add_months_iso(today, HORIZON_FUTURE_MONTHS))
  derivation = _DERIVERS[kind](record, window, today)
  derivation.agreement.sources = record.sources
  derivation.deadlines = [d for d in derivation.deadlines if d.due_on >= today]
  return derivation


def _rental(record: _SettledRecord, window: _Window, _today: str) -> Derivation:
  counterparty = _party(record, "landlord")
  amount = _money(record.number("monthly_rent"))
  currency = _currency(record, "rent_currency")
  starts_on, ends_on = record.date("starts_on"), record.date("ends_on")
  notice_months = record.number("notice_months")
  renewal_terms = record.text("renewal_terms")
  title = _titled("Hyresavtal", record.text("premises_address"), counterparty.shown)

  obligations: list[ObligationDraft] = []
  if amount is not None and starts_on:
    obligations += _payments(_series(starts_on, "monthly", window, ends_on), amount, currency, ["monthly_rent", "starts_on"])
    deposit = _money(record.number("deposit_amount"))
    if deposit is not None and starts_on in window:
      obligations.append(ObligationDraft("deposit", starts_on, deposit, currency, estimate=False, fields=["deposit_amount", "starts_on"]))
  deadlines = _notice(title, ends_on, notice_months)
  if ends_on:
    deadlines.append(DeadlineDraft("end", f"{title} löper ut{', förlängs annars' if renewal_terms else ''}", ends_on, "normal", ["ends_on"]))
  agreement = AgreementDraft("rental", title, counterparty, starts_on, ends_on, _months(notice_months), renewal_terms, amount, currency, "monthly")
  return Derivation(agreement, obligations, deadlines, record.missing("monthly_rent", "starts_on"))


def _lease(record: _SettledRecord, window: _Window, _today: str) -> Derivation:
  counterparty = _party(record, "lessor")
  amount = _money(record.number("monthly_fee"))
  currency = _currency(record)
  starts_on = record.date("starts_on")
  ends_on = _end_or_term(record, "ends_on", starts_on, record.number("term_months"))
  title = _titled("Leasingavtal", record.text("object_description"), counterparty.shown)

  obligations: list[ObligationDraft] = []
  if amount is not None and starts_on:
    obligations += _payments(_series(starts_on, "monthly", window, ends_on), amount, currency, ["monthly_fee", "starts_on"])
    first = _money(record.number("first_payment"))
    if first is not None and starts_on in window:
      obligations.append(ObligationDraft("first_payment", starts_on, first, currency, estimate=False, fields=["first_payment", "starts_on"]))
    residual = _money(record.number("residual_value"))
    if residual is not None and ends_on and ends_on in window:
      obligations.append(ObligationDraft("residual", ends_on, residual, currency, estimate=False, fields=["residual_value", "ends_on"]))
  agreement = AgreementDraft("lease", title, counterparty, starts_on, ends_on, amount=amount, currency=currency, period="monthly")
  return Derivation(agreement, obligations, _expires(title, ends_on), record.missing("monthly_fee", "starts_on"))


def _loan(record: _SettledRecord, window: _Window, _today: str) -> Derivation:
  counterparty = _party(record, "lender")
  principal = record.number("principal")
  currency = _currency(record)
  rate = record.number("interest_rate")
  starts_on = record.date("disbursed_on")
  term_months = record.number("term_months")
  ends_on = _end_or_term(record, "maturity_on", starts_on, term_months)
  free_months = record.number("amortisation_free_months") or 0.0
  step = _period_months(record.text("instalment_frequency"))
  printed = record.number("instalment_amount")
  # A bullet loan (free months cover the whole term, nothing printed as an instalment) is repaid at maturity.
  periodic = printed is not None or (term_months is not None and free_months < term_months)
  instalment = printed
  if instalment is None and periodic and term_months is not None and principal is not None:
    instalment = round_ore_double(principal / max(1.0, js_math_round((term_months - free_months) / step)))
  # Interest that compounds or falls due at maturity or conversion is never a monthly payment.
  interest_accrues = _interest_accrues_until_maturity(record.text("interest_terms"))
  title = _titled("Lån", record.text("loan_number"), counterparty.shown)

  obligations: list[ObligationDraft] = []
  first_amortisation = add_months_iso(starts_on, free_months + step) if starts_on and periodic and instalment is not None else None
  if starts_on and principal is not None:
    remaining = principal
    last = ends_on if ends_on and ends_on < window.to else window.to
    for k in range(1, 601):
      due_on = add_months_iso(starts_on, k * step)
      if due_on > last:
        break
      if rate is not None and not interest_accrues and due_on in window:
        interest = from_double(round_ore_double(((remaining * rate) / 100) * (step / 12)))
        obligations.append(ObligationDraft("interest", due_on, interest, currency, estimate=True, fields=["principal", "interest_rate", "disbursed_on"]))
      if first_amortisation and instalment is not None and due_on >= first_amortisation:
        if due_on in window:
          fields = ["principal", "term_months", "disbursed_on"] if printed is None else ["instalment_amount", "disbursed_on"]
          obligations.append(ObligationDraft("amortisation", due_on, from_double(instalment), currency, estimate=printed is None, fields=fields))
        remaining = max(0.0, round_ore_double(remaining - instalment))
    if not periodic and ends_on and ends_on in window:
      # What comes on top (compounded interest) is not printed, so the amount is the principal and never matched on its own.
      amount = from_double(principal)
      obligations.append(ObligationDraft("amortisation", ends_on, amount, currency, estimate=interest_accrues, fields=["principal", "maturity_on"]))
  deadlines: list[DeadlineDraft] = []
  if ends_on:
    deadlines.append(DeadlineDraft("maturity", f"{title} förfaller till slutbetalning", ends_on, "important", ["maturity_on"]))
  if first_amortisation and free_months > 0 and (not ends_on or first_amortisation < ends_on):
    starts = f"Amorteringen på {_lower(title)} börjar"
    deadlines.append(DeadlineDraft("amortisation_start", starts, first_amortisation, "normal", ["disbursed_on", "amortisation_free_months"]))
  agreement = AgreementDraft(
    "loan",
    title,
    counterparty,
    starts_on,
    ends_on,
    amount=_money(instalment if periodic else principal),
    currency=currency,
    period=_period_for_months(step) if periodic else "one_time",
    principal=_money(principal),
    interest_rate=_money(rate),
  )
  return Derivation(agreement, obligations, deadlines, record.missing("principal", "disbursed_on"))


def _subscription(record: _SettledRecord, window: _Window, today: str) -> Derivation:
  counterparty = _party(record, "provider")
  amount = _money(record.number("fee_amount"))
  currency = _currency(record)
  period = _period_from_enum(record.text("fee_period")) or "monthly"
  starts_on, ends_on = record.date("starts_on"), record.date("ends_on")
  auto_renewal = record.text("auto_renewal") == "yes"
  notice_months = _months_from_prose(record.text("notice_period"))
  title = _titled("Abonnemang", record.text("service_description"), counterparty.shown)

  obligations: list[ObligationDraft] = []
  if amount is not None:
    fields = ["fee_amount", "fee_period", "starts_on"] if starts_on else ["fee_amount", "fee_period"]
    obligations = _payments(_series(starts_on or today, period, window, ends_on), amount, currency, fields)
  deadlines = _notice(title, ends_on, notice_months, "notice_period")
  if ends_on:
    ends = f"Bindningstiden för {_lower(title)} går ut{', förlängs annars automatiskt' if auto_renewal else ''}"
    deadlines.append(DeadlineDraft("end", ends, ends_on, "normal", ["ends_on"]))
  renewal_terms = "Förlängs automatiskt" if auto_renewal else None
  agreement = AgreementDraft("subscription", title, counterparty, starts_on, ends_on, _months(notice_months), renewal_terms, amount, currency, period)
  return Derivation(agreement, obligations, deadlines, record.missing("fee_amount"))


def _insurance(record: _SettledRecord, window: _Window, _today: str) -> Derivation:
  counterparty = _party(record, "insurer")
  amount = _money(record.number("premium_amount"))
  currency = _currency(record)
  period = _period_from_enum(record.text("premium_period")) or "yearly"
  starts_on, ends_on = record.date("starts_on"), record.date("ends_on")
  notice_months = record.number("notice_months")
  auto_renewal = record.text("auto_renewal") == "yes"
  title = _titled("Försäkring", record.text("policy_number"), counterparty.shown)
  record.text("cover_description")

  obligations: list[ObligationDraft] = []
  if amount is not None and starts_on:
    obligations = _payments(_series(starts_on, period, window, ends_on), amount, currency, ["premium_amount", "premium_period", "starts_on"])
  deadlines = _notice(title, ends_on, notice_months)
  if ends_on:
    deadlines.append(DeadlineDraft("end", f"{title} {'förnyas' if auto_renewal else 'löper ut'}", ends_on, "normal", ["ends_on"]))
  renewal_terms = "Förnyas automatiskt" if auto_renewal else None
  agreement = AgreementDraft("insurance", title, counterparty, starts_on, ends_on, _months(notice_months), renewal_terms, amount, currency, period)
  return Derivation(agreement, obligations, deadlines, record.missing("premium_amount", "starts_on"))


def _employment(record: _SettledRecord, _window: _Window, _today: str) -> Derivation:
  # Salary runs through payroll, never through expected payments.
  name = record.text("employee_name")
  amount = _money(record.number("monthly_salary"))
  currency = _currency(record)
  starts_on, ends_on = record.date("starts_on"), record.date("ends_on")
  notice_months = record.number("notice_months")
  form = record.text("employment_form")
  title = _titled("Anställningsavtal", name if name is not None else record.text("role_title"))
  deadlines: list[DeadlineDraft] = []
  if ends_on:
    ends = f"Provanställningen för {name if name is not None else 'anställd'} går ut" if form == "probation" else f"{title} löper ut"
    deadlines.append(DeadlineDraft("end", ends, ends_on, "important", ["ends_on"]))
  period: Period | None = "monthly" if amount is not None else None
  agreement = AgreementDraft("employment", title, DraftCounterparty(name), starts_on, ends_on, _months(notice_months), None, amount, currency, period)
  return Derivation(agreement, [], deadlines, record.missing("employee_name"))


def _shareholder(record: _SettledRecord, _window: _Window, _today: str) -> Derivation:
  starts_on = record.date("effective_on") or record.date("signed_on")
  ends_on = record.date("ends_on")
  company = record.text("company_name") or ""
  # An adherence agreement is its own signed document, filed under the joining party, never as a second copy of the main
  # agreement.
  adherence = record.text("adherence") == "yes"
  joining = _party(record, "adhering_party") if adherence else DraftCounterparty()
  if adherence:
    title = _one_line(f"Anslutningsavtal {joining.shown or ''} till aktieägaravtal {company}")
  else:
    title = _titled("Aktieägaravtal", company)
  # Read for its source: the parties are what the page shows as the excerpt.
  record.text("parties_summary")
  agreement = AgreementDraft("shareholder", title, joining, starts_on, ends_on)
  return Derivation(agreement, [], _expires(title, ends_on), record.missing("parties_summary"))


def _investment(record: _SettledRecord, window: _Window, _today: str) -> Derivation:
  counterparty = _party(record, "investor")
  amount = _money(record.number("investment_amount"))
  currency = _currency(record)
  closing_on = record.date("closing_on")
  starts_on = record.date("signed_on")
  adherence = record.text("adherence") == "yes"
  title = _one_line(f"Investering {counterparty.shown or ''}{' (anslutning)' if adherence else ''}")
  obligations: list[ObligationDraft] = []
  if amount is not None and closing_on and closing_on in window:
    obligations = _payments([closing_on], amount, currency, ["investment_amount", "closing_on"], "in")
  deadlines = [DeadlineDraft("closing", f"Tillträde för {_lower(title)}", closing_on, "important", ["closing_on"])] if closing_on else []
  agreement = AgreementDraft("investment", title, counterparty, starts_on, amount=amount, currency=currency, period="one_time")
  return Derivation(agreement, obligations, deadlines, record.missing("investment_amount"))


def _customer(record: _SettledRecord, window: _Window, _today: str) -> Derivation:
  counterparty = _party(record, "customer")
  amount = _money(record.number("fee_amount"))
  currency = _currency(record)
  period = _period_from_enum(record.text("fee_period")) or "monthly"
  starts_on, ends_on = record.date("starts_on"), record.date("ends_on")
  notice_months = record.number("notice_months")
  title = _titled("Kundavtal", counterparty.shown if counterparty.shown is not None else record.text("service_description"))
  obligations: list[ObligationDraft] = []
  if amount is not None and starts_on:
    obligations = _payments(_series(starts_on, period, window, ends_on), amount, currency, ["fee_amount", "fee_period", "starts_on"], "in")
  deadlines = [*_notice(title, ends_on, notice_months), *_expires(title, ends_on)]
  agreement = AgreementDraft("customer", title, counterparty, starts_on, ends_on, _months(notice_months), None, amount, currency, period)
  return Derivation(agreement, obligations, deadlines, record.missing("fee_amount", "starts_on"))


def _other(record: _SettledRecord, _window: _Window, _today: str) -> Derivation:
  counterparty = _party(record, "counterparty")
  amount = _money(record.number("amount"))
  currency = _currency(record)
  starts_on = record.date("starts_on") or record.date("signed_on")
  ends_on = record.date("ends_on")
  notice_months = record.number("notice_months")
  title = _titled("Avtal", counterparty.shown)
  record.text("subject")
  deadlines = [*_notice(title, ends_on, notice_months), *_expires(title, ends_on)]
  period: Period | None = "one_time" if amount is not None else None
  agreement = AgreementDraft("other", title, counterparty, starts_on, ends_on, _months(notice_months), None, amount, currency, period)
  return Derivation(agreement, [], deadlines, record.missing("subject"))


_DERIVERS: Final[dict[AgreementKind, Callable[[_SettledRecord, _Window, str], Derivation]]] = {
  "rental": _rental,
  "lease": _lease,
  "loan": _loan,
  "subscription": _subscription,
  "insurance": _insurance,
  "employment": _employment,
  "shareholder": _shareholder,
  "investment": _investment,
  "customer": _customer,
  "other": _other,
}


def _party(record: _SettledRecord, prefix: str) -> DraftCounterparty:
  """A settled name and organisation number; when the name did not settle, its reading as a hint for display only."""
  name = record.text(f"{prefix}_name")
  return DraftCounterparty(name, record.text(f"{prefix}_org_number"), None if name else record.hint(f"{prefix}_name"))


def _money(value: float | None) -> Decimal | None:
  return None if value is None else from_double(value)


def _months(value: float | None) -> int | float | None:
  """A whole number of months as an int, as the integer column takes it."""
  return int(value) if value is not None and value.is_integer() else value


def _currency(record: _SettledRecord, name: str = "currency") -> str:
  currency = record.text(name)
  return "SEK" if currency is None else currency


def _titled(noun: str, *names: str | None) -> str:
  """The noun and the first name there is."""
  return js_trim(f"{noun} {next((n for n in names if n is not None), '')}")


_SPACES = js_re(r"\s+")


def _one_line(title: str) -> str:
  return js_trim(_SPACES.sub(" ", title))


def _end_or_term(record: _SettledRecord, name: str, starts_on: str | None, term_months: float | None) -> str | None:
  """The printed end, else the start plus the term."""
  return record.date(name) or (add_months_iso(starts_on, term_months) if starts_on and term_months is not None else None)


def _series(anchor: str, period: Period, window: _Window, end: str | None) -> list[str]:
  if period == "one_time":
    return [anchor] if anchor in window else []
  return monthly_series(anchor, _PERIOD_MONTHS[period], from_=window.from_, to=window.to, end=end)


def _payments(dates: list[str], amount: Decimal, currency: str, fields: list[str], direction: Literal["out", "in"] = "out") -> list[ObligationDraft]:
  return [ObligationDraft("payment", due_on, amount, currency, estimate=False, fields=fields, direction=direction) for due_on in dates]


def _notice(title: str, ends_on: str | None, notice_months: float | None, notice_field: str = "notice_months") -> list[DeadlineDraft]:
  if not ends_on or notice_months is None:
    return []
  last_day = add_months_iso(ends_on, -notice_months)
  return [DeadlineDraft("notice", f"Sista dag att säga upp {_lower(title)}", last_day, "important", ["ends_on", notice_field])]


def _expires(title: str, ends_on: str | None) -> list[DeadlineDraft]:
  return [DeadlineDraft("end", f"{title} löper ut", ends_on, "normal", ["ends_on"])] if ends_on else []


_DEFINITE: Final = {
  "Hyresavtal": "hyresavtalet",
  "Anslutningsavtal": "anslutningsavtalet",
  "Leasingavtal": "leasingavtalet",
  "Lån": "lånet",
  "Abonnemang": "abonnemanget",
  "Försäkring": "försäkringen",
  "Anställningsavtal": "anställningsavtalet",
  "Aktieägaravtal": "aktieägaravtalet",
  "Investering": "investeringen",
  "Kundavtal": "kundavtalet",
  "Avtal": "avtalet",
}


def _lower(title: str) -> str:
  """ "Hyresavtal Vasagatan 12" reads "hyresavtalet Vasagatan 12" inside a sentence."""
  head, *rest = title.split(" ")
  return " ".join([_DEFINITE.get(head, head.lower()), *rest])


_ACCRUES = js_re(
  r"compound|kapitalis|added to the (loan|principal)|läggs till (lånet|kapitalet)|vid förfall|(on|at|upon) (the )?maturity|upon conversion|vid konvertering",
  "i",
)


def _interest_accrues_until_maturity(terms: str | None) -> bool:
  """Interest that is compounded, added to the loan, or paid at maturity or conversion, as the terms describe it."""
  return terms is not None and _ACCRUES.search(terms) is not None


_QUARTERLY = js_re(r"kvartal|quarter", "i")
_YEARLY = js_re(r"\b(år|year|annual)", "i")


def _period_months(prose: str | None) -> int:
  """Months between instalments from prose such as "kvartalsvis" or "per year"; monthly when unsaid. JavaScript's \\b is ASCII, so
  "per år" reads as monthly here as in Accounted (docs/port/FOLLOWUPS.md)."""
  if not prose:
    return 1
  if _QUARTERLY.search(prose):
    return 3
  return 12 if _YEARLY.search(prose) else 1


def _period_for_months(months: int) -> Period:
  return "yearly" if months == 12 else "quarterly" if months == 3 else "monthly"


def _period_from_enum(value: str | None) -> Period | None:
  match value:
    case "monthly" | "quarterly" | "yearly" | "one_time":
      return value
    case _:
      return None


_MONTHS = js_re(r"(\d+)\s*(mån|month)", "i")
_DAYS = js_re(r"(\d+)\s*(dag|day)", "i")


def _months_from_prose(prose: str | None) -> float | None:
  """ "3 månader" or "90 dagar" as whole months; None when the prose says something else."""
  if not prose:
    return None
  if months := _MONTHS.search(prose):
    return float(months[1])
  if days := _DAYS.search(prose):
    return js_math_round(float(days[1]) / 30)
  return None
