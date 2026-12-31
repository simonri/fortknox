"""The checks of the nightly lint (port of src/lib/arkiv/lint/checks.ts), pure: what the archive knows against what the rest of
the product believes. Each returns findings a person can act on, keyed so a rerun updates rather than repeats. Nothing here
changes settings or records: a finding proposes, a person applies."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NamedTuple

from api.arkiv.facts.derive_company import LedgerLine
from api.arkiv.graph.build import months_back_iso
from api.common.dates import add_months_iso, days_between_iso
from api.common.invariants.org_number import org_number_key, same_org_number
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.models.arkiv import ArkivFindingKind, ArkivFindingSeverity, ArkivFindingSubjectKind
from api.money import round_ore


@dataclass(frozen=True, slots=True)
class FindingDraft:
  kind: ArkivFindingKind
  key: str
  """Stable per company: `<kind>:<what>`."""
  severity: ArkivFindingSeverity
  subject_kind: ArkivFindingSubjectKind
  subject_id: str | None
  detail: dict[str, Any]


def _finding(
  kind: ArkivFindingKind, what: str, severity: ArkivFindingSeverity, subject_kind: ArkivFindingSubjectKind, subject_id: str | None, detail: dict[str, Any]
) -> FindingDraft:
  return FindingDraft(kind, f"{kind}:{what}", severity, subject_kind, subject_id, detail)


# ── settings ────────────────────────────────────────────────────────────────────────────────────────────────────

_NOT_A_DIGIT = js_re(r"\D")
_SPACES = js_re(r"\s+")
_YEARLY = js_re("beskattningsår|helår|yearly|annual|årsvis")
_QUARTERLY = js_re("kvartal|quarter|tremånader|tre månader")
_MONTHLY = js_re("månad|month")
_THREE_MONTHS = js_re("tre|three|kvartal")
_CASH = js_re("bokslutsmetod|kontantmetod|cash")
_ACCRUAL = js_re("faktureringsmetod|accrual")
_FISCAL_YEAR = js_re(r"(\d{2})(\d{2})\s*[-–]\s*\d{4}")


def _yes_no(value: str) -> bool | None:
  if value in ("yes", "approved"):
    return True
  return False if value in ("no", "not_approved") else None


def moms_period_from_text(text: str) -> str | None:
  """ "helt beskattningsår", "kvartal", "varje månad": the settings value, or None for wording such as "januari 2026"."""
  t = text.lower()
  if _YEARLY.search(t):
    return "yearly"
  if _QUARTERLY.search(t):
    return "quarterly"
  if _MONTHLY.search(t) and not _THREE_MONTHS.search(t):
    return "monthly"
  return None


def accounting_method_from_text(text: str) -> str | None:
  t = text.lower()
  if _CASH.search(t):
    return "cash"
  return "accrual" if _ACCRUAL.search(t) else None


def fiscal_year_start_month(text: str) -> int | None:
  """ "0101 - 1231" or "0501-0430": the month the fiscal year starts."""
  found = _FISCAL_YEAR.search(text)
  month = int(found[1]) if found else 0
  return month if 1 <= month <= 12 else None


def _same_name(a: str, b: str) -> bool:
  return js_trim(_SPACES.sub(" ", a.lower())) == js_trim(_SPACES.sub(" ", b.lower()))


class SettingsRule(NamedTuple):
  predicate: str
  field: str
  proposed: Callable[[str], Any]
  """The settings value the fact implies; None when the fact's wording says nothing usable."""
  same: Callable[[Any, Any], bool] = lambda current, proposed: current == proposed


SETTINGS_RULES = (
  SettingsRule("legal_name", "company_name", js_trim, _same_name),
  SettingsRule("org_number", "org_number", lambda v: org_number_key(v) or _NOT_A_DIGIT.sub("", v), same_org_number),
  SettingsRule("f_skatt", "f_skatt", _yes_no),
  SettingsRule("vat_registered", "vat_registered", _yes_no),
  SettingsRule("employer_registered", "employer_registered", _yes_no),
  SettingsRule("vat_period", "moms_period", moms_period_from_text),
  SettingsRule("vat_method", "accounting_method", accounting_method_from_text),
  SettingsRule("fiscal_year", "fiscal_year_start_month", fiscal_year_start_month),
)
SETTINGS_FIELDS = tuple(rule.field for rule in SETTINGS_RULES)
"""The settings a company fact can contradict."""


def settings_mismatches(facts: Sequence[Mapping[str, Any]], settings: Mapping[str, Any]) -> list[FindingDraft]:
  """One finding per setting a confirmed fact contradicts. An unset setting contradicts nothing."""
  out = []
  for rule in SETTINGS_RULES:
    fact = next((f for f in facts if f["predicate"] == rule.predicate), None)
    if fact is None:
      continue
    proposed = rule.proposed(fact["value_text"])
    current = settings.get(rule.field)
    if proposed is None or proposed == "" or current is None or rule.same(current, proposed):
      continue
    sources = fact["sources"]
    out.append(
      _finding(
        ArkivFindingKind.SETTINGS_MISMATCH,
        rule.field,
        ArkivFindingSeverity.WARNING,
        ArkivFindingSubjectKind.COMPANY,
        None,
        {
          "field": rule.field,
          "current": current,
          "proposed": proposed,
          "fact_id": fact["id"],
          "fact_value": fact["value_text"],
          "source_document_id": fact["source_document_id"],
          "page": sources[0].get("page") if isinstance(sources, list) and sources and isinstance(sources[0], dict) else None,
        },
      )
    )
  return out


# ── agreements ──────────────────────────────────────────────────────────────────────────────────────────────────

NO_COUNTERPARTY_KINDS = frozenset({"shareholder", "employment"})
"""Kinds with parties rather than one counterparty: a shareholders agreement, an employment contract."""

ENDING_WITHIN_DAYS = 60
"""Days ahead an agreement's end is worth a finding when the notice period is unknown."""


@dataclass(frozen=True, slots=True, kw_only=True)
class AgreementForLint:
  id: str
  kind: str
  title: str
  status: str
  starts_on: str | None
  ends_on: str | None
  amount: Decimal | None
  principal: Decimal | None
  notice_months: int | None
  counterparty_party_id: str | None
  counterparty_name: str | None


def agreement_findings(agreements: Sequence[AgreementForLint], today: str) -> list[FindingDraft]:
  out = []
  for a in agreements:
    if a.status != "active":
      continue
    if a.ends_on and a.notice_months is None:
      days = days_between_iso(today, a.ends_on)
      if 0 <= days <= ENDING_WITHIN_DAYS:
        detail = {"title": a.title, "ends_on": a.ends_on, "days": days}
        out.append(_finding(ArkivFindingKind.AGREEMENT_ENDING, a.id, ArkivFindingSeverity.WARNING, ArkivFindingSubjectKind.AGREEMENT, a.id, detail))
    if not a.counterparty_party_id and a.kind not in NO_COUNTERPARTY_KINDS:
      detail = {"title": a.title, "counterparty_name": a.counterparty_name}
      out.append(_finding(ArkivFindingKind.AGREEMENT_NO_COUNTERPARTY, a.id, ArkivFindingSeverity.INFO, ArkivFindingSubjectKind.AGREEMENT, a.id, detail))
  return [*out, *duplicate_agreements(agreements)]


def duplicate_agreements(agreements: Sequence[AgreementForLint]) -> list[FindingDraft]:
  """The same contract read from two files (a draft and the signed scan) becomes two agreements with the same kind,
  counterparty, amount and start."""
  groups: dict[tuple[str, str, Decimal, str], list[AgreementForLint]] = {}
  for a in agreements:
    who = js_trim((a.counterparty_name or "" if a.counterparty_party_id is None else a.counterparty_party_id).lower())
    money = a.amount if a.principal is None else a.principal
    if a.status != "active" or not who or money is None:
      continue
    groups.setdefault((a.kind, who, money, a.starts_on or ""), []).append(a)
  out = []
  for group in groups.values():
    if len(group) < 2:
      continue
    group.sort(key=lambda a: a.id)
    out.append(
      _finding(
        ArkivFindingKind.AGREEMENT_DUPLICATE,
        "+".join(a.id[:8] for a in group),
        ArkivFindingSeverity.INFO,
        ArkivFindingSubjectKind.AGREEMENT,
        group[0].id,
        {"agreement_ids": [a.id for a in group], "titles": [a.title for a in group]},
      )
    )
  return out


# ── documents ───────────────────────────────────────────────────────────────────────────────────────────────────


def duplicate_documents(documents: Sequence[Mapping[str, Any]]) -> list[FindingDraft]:
  """Two admitted documents (`{document_id, file_name, content_sha256}`) with the same page text: the same file uploaded
  twice, or a copy of one already in the archive."""
  groups: dict[str, list[Mapping[str, Any]]] = {}
  for d in documents:
    if d["content_sha256"]:
      groups.setdefault(d["content_sha256"], []).append(d)
  out = []
  for sha, group in groups.items():
    if len(group) < 2:
      continue
    group.sort(key=lambda d: d["document_id"])
    out.append(
      _finding(
        ArkivFindingKind.DUPLICATE_DOCUMENT,
        sha[:16],
        ArkivFindingSeverity.INFO,
        ArkivFindingSubjectKind.DOCUMENT,
        group[0]["document_id"],
        {"document_ids": [d["document_id"] for d in group], "file_names": [d["file_name"] for d in group]},
      )
    )
  return out


def stuck_documents(jobs: Sequence[Mapping[str, Any]]) -> list[FindingDraft]:
  """One finding per document with a job (`{document_id, file_name, kind, last_error}`) that gave up, naming the first step."""
  first: dict[str, Mapping[str, Any]] = {}
  for job in jobs:
    first.setdefault(job["document_id"], job)
  return [
    _finding(
      ArkivFindingKind.DOCUMENT_STUCK,
      document_id,
      ArkivFindingSeverity.WARNING,
      ArkivFindingSubjectKind.DOCUMENT,
      document_id,
      {"file_name": job["file_name"], "step": job["kind"], "last_error": None if job["last_error"] is None else js_slice(job["last_error"], 200)},
    )
    for document_id, job in first.items()
  ]


# ── what the books say should exist ─────────────────────────────────────────────────────────────────────────────


class AccountRange(NamedTuple):
  from_: str
  to: str

  def holds(self, account: str) -> bool:
    return self.from_ <= account <= self.to


@dataclass(frozen=True, slots=True, kw_only=True)
class ExpectationRule:
  """The cost accounts or the balance accounts that prove an agreement of a kind, and how many months of evidence it takes.
  Money-backed rules only: a single transaction never asks anyone for anything."""

  id: str
  expected_type: str
  agreement_kind: str
  label: str
  hint: str
  min_months: int
  cost: tuple[AccountRange, ...] = ()
  balance: tuple[AccountRange, ...] = ()


EXPECTATION_RULES = (
  ExpectationRule(
    id="loan",
    expected_type="agreement.loan",
    agreement_kind="loan",
    label="Låneavtal",
    hint="Skuldebrev eller låneavtal, oftast en PDF från banken eller Almi i mejlen kring utbetalningen.",
    cost=(AccountRange("8410", "8419"),),
    balance=(AccountRange("2350", "2359"), AccountRange("2390", "2399"), AccountRange("2840", "2849")),
    min_months=3,
  ),
  ExpectationRule(
    id="rent",
    expected_type="agreement.rental",
    agreement_kind="rental",
    label="Hyresavtal",
    hint="Hyresavtalet, ofta en PDF från hyresvärden eller i mejlen kring inflyttningen.",
    cost=(AccountRange("5010", "5019"),),
    min_months=3,
  ),
)


def _on(lines: Sequence[LedgerLine], ranges: Sequence[AccountRange]) -> list[LedgerLine]:
  return [line for line in lines if any(r.holds(line.account_number) for r in ranges)]


def _months_with_balance(lines: Sequence[LedgerLine], today: str) -> int:
  """How many of the six months up to and including today's the lines leave a balance in, computed from every line given: a
  loan paid out a year ago moves nothing for months and is still a loan."""
  months = [add_months_iso(f"{today[:7]}-01", -n)[:7] for n in range(6)]
  return sum(abs(sum((line.credit - line.debit for line in lines if line.entry_date[:7] <= month), Decimal(0))) >= Decimal("0.01") for month in months)


def expected_documents(lines: Sequence[LedgerLine], agreements: Sequence[AgreementForLint], today: str) -> list[FindingDraft]:
  """A recurring cost or a standing balance in the last six months with no active agreement of that kind in the archive."""
  since = months_back_iso(today, 6)
  recent = [line for line in lines if line.entry_date >= since and line.debit > 0]
  out = []
  for rule in EXPECTATION_RULES:
    if any(a.kind == rule.agreement_kind and a.status == "active" for a in agreements):
      continue
    cost, balance = _on(recent, rule.cost), _on(lines, rule.balance)
    cost_months, balance_months = len({line.entry_date[:7] for line in cost}), _months_with_balance(balance, today)
    if max(cost_months, balance_months) < rule.min_months:
      continue
    evidence = {
      "cost_months": cost_months,
      "cost_total": round_ore(sum((line.debit for line in cost), Decimal(0))),
      "balance_months": balance_months,
      "accounts": sorted({line.account_number for line in [*cost, *balance]}),
      "since": since,
    }
    out.append(
      _finding(
        ArkivFindingKind.DOCUMENT_EXPECTED,
        rule.id,
        ArkivFindingSeverity.INFO,
        ArkivFindingSubjectKind.COMPANY,
        None,
        {"rule": rule.id, "expected_type": rule.expected_type, "evidence": evidence},
      )
    )
  return out
