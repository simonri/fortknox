"""The canonical årsredovisning (src/lib/bokslut/arsredovisning/model.ts): the report with the compliance profile, the size and
framework checks, the K3 steps that need the size class, the validation and the iXBRL input."""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, NamedTuple, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.build_data import (
  K3_CASH_FLOW_FAILED_WARNING,
  K3_CASH_FLOW_TAX_ALLOCATION_WARNING,
  K3BuildContext,
  build_arsredovisning_report,
  k3_contents_notice,
)
from api.annual_report.cash_flow_omission import cash_flow_omission_rule, resolve_cash_flow_omission
from api.annual_report.completeness import validate_annual_report_completeness, validate_statement_integrity
from api.annual_report.compliance_types import (
  ANNUAL_REPORT_SCHEMA_VERSION,
  AnnualReportDisclosureState,
  AnnualReportEligibilityResult,
  AnnualReportProfile,
  AnnualReportSizeMetrics,
  AnnualReportValidationStage,
  CanonicalAnnualReport,
  CertificateSigner,
)
from api.annual_report.disclosures.evaluation import evaluate_disclosures
from api.annual_report.disclosures.facts import temporary_difference_signals
from api.annual_report.disclosures.types import DisclosureContext, DisclosureEvaluation, DisclosurePlacement, K3FirstYearStatus
from api.annual_report.eligibility import K3ScopeInput, evaluate_annual_report_eligibility
from api.annual_report.ixbrl.k2_mapper import ConceptAmounts, StatementTotals
from api.annual_report.ixbrl.k3_release import k3_ixbrl_enabled
from api.annual_report.k3_release import k3_arsredovisning_released_for
from api.annual_report.narrative_service import get_medelantal_override
from api.annual_report.profile_service import get_annual_report_profile
from api.annual_report.signature_service import list_signature_requests
from api.annual_report.types import ArsredovisningData, CashFlowOmissionState, NoteEntry
from api.closing import service as closing
from api.common.js_json import to_js_value
from api.companies.accounting_framework import PreviousYearFramework, is_reliable_framework_source
from api.companies.entity_type import cash_flow_statement_requirement, is_entity_type, keeps_share_register
from api.corporate import service as corporate
from api.salary.medelantal import resolve_medelantal_anstallda


class _IxbrlStatements(NamedTuple):
  rr: ConceptAmounts
  br: ConceptAmounts
  totals: StatementTotals


def report_metrics(
  report: ArsredovisningData, employees: Iterable[Mapping[str, Any]], previous_medelantal_override: int | None = None
) -> AnnualReportSizeMetrics:
  """Size metrics for the ÅRL 1:3 § and K2-relief thresholds. The employee figure is the same one the note and the iXBRL fact
  disclose: a manual override on the period's narrative wins over the FTE average, so the eligibility verdict and the document
  cannot disagree about how many people the company employs."""
  employees = list(employees)
  revenue = {row["year"]: row["net_revenue"] for row in reversed(report["forvaltningsberattelse"]["flerarsoversikt"])}
  period, previous = report["fiscal_period"], report["previous_period"]
  return {
    "current": {
      "employees": resolve_medelantal_anstallda(
        report["disclosures"]["medelantal_anstallda_override"], employees, period["period_start"], period["period_end"]
      ),
      "balance_sheet_total": report["balansrakning"]["total_assets"],
      "net_revenue": revenue.get(period["name"]),
    },
    "previous": {
      "employees": resolve_medelantal_anstallda(previous_medelantal_override, employees, previous["period_start"], previous["period_end"]),
      "balance_sheet_total": report["balansrakning"]["total_assets_previous"],
      "net_revenue": revenue.get(previous["name"]),
    }
    if previous
    else None,
  }


def _disclosure_state(report: ArsredovisningData) -> AnnualReportDisclosureState:
  confirmed, management = report["disclosures"]["confirmations"], report["forvaltningsberattelse"]
  return {
    "long_term_debt_over_five_years_confirmed": confirmed["long_term_debt_over_five_years"],
    "securities_pledged_confirmed": confirmed["securities_pledged"],
    "contingent_liabilities_confirmed": confirmed["contingent_liabilities"],
    "parent_company_confirmed": confirmed["parent_company"],
    "agm_disposition_outcome": management["agm_disposition_outcome"],
    "agm_disposition_decision": management["agm_disposition_decision"],
  }


def apply_cash_flow_omission(
  report: ArsredovisningData, eligibility: AnnualReportEligibilityResult, metrics: AnnualReportSizeMetrics, profile: AnnualReportProfile
) -> None:
  """K3 kassaflödesanalys omission: decided here, not in build_arsredovisning_data, because the law keys it on the ÅRL 1:3 § size
  classification computed from the finished report (cash_flow_omission.py). A request the law does not allow leaves the statement
  in; completeness then says why."""
  if report["accounting_framework"] != "k3":
    return
  entity_type = report["company"]["entity_type"]
  form_requirement = cash_flow_statement_requirement(entity_type) if is_entity_type(entity_type) else None
  rule = cash_flow_omission_rule(
    framework=report["accounting_framework"],
    size_classification=eligibility["size_classification"],
    metrics=metrics,
    securities_traded_on_regulated_market=profile["securities_traded_on_regulated_market"],
    form_requirement=form_requirement,
  )
  requested = report["disclosures"]["omit_kassaflodesanalys"]
  confirmed = report["disclosures"]["kassaflodesanalys_omission_confirmed"]
  # A mindre företag's K3 document carries no kassaflödesanalys: the statement is voluntary for it (ÅRL 2 kap. 1 §) and the
  # generated one does not yet meet K3 kapitel 7, so it is left out rather than offered. A större företag (blocked as
  # AR-K3-STORRE-UNSUPPORTED) keeps it, and so does a form that must always have one (a bostadsrättsförening, ÅRL 2 kap. 1 §): the
  # rule is then 'forbidden' and the statement is never withheld.
  omission: CashFlowOmissionState
  if rule != "forbidden":
    omission = {"rule": rule, "requested": requested, "confirmed": confirmed, "omitted": True, "withheld": True}
  else:
    omission = resolve_cash_flow_omission(rule=rule, requested=requested, confirmed=confirmed, required_by_form=form_requirement == "always")
  report["kassaflodesanalys_omission"] = omission
  if omission["omitted"]:
    report.pop("kassaflodesanalys", None)
    report["warnings"] = [
      k3_contents_notice(False) if warning == k3_contents_notice(True) else warning
      for warning in report["warnings"]
      if warning not in (K3_CASH_FLOW_FAILED_WARNING, K3_CASH_FLOW_TAX_ALLOCATION_WARNING)
    ]


def k3_first_year_status(previous_year: PreviousYearFramework, *, has_previous_period: bool, profile_answer: str | None) -> K3FirstYearStatus:
  """Whether this is the company's first K3 year (K3 35.3). The per-year framework record wins when it can be relied on (an
  election, or a year that followed its own previous year); otherwise the profile answer decides, and a contradiction (no previous
  report although Fortknox holds a previous year) or no answer is unknown."""
  if previous_year.fiscal_period_id and previous_year.reliable and previous_year.framework:
    return "not_first" if previous_year.framework == "k3" else "after_k2"
  if profile_answer == "k3":
    return "not_first"
  if profile_answer == "k2":
    return "after_k2"
  if profile_answer == "none":
    return "unknown" if previous_year.fiscal_period_id or has_previous_period else "new_company"
  return "unknown"


# The matrix notes printed right after the principles; the others come last.
_NOTES_AFTER_PRINCIPLES = frozenset({"not.avvikelser", "not.principbyte", "not.rattelse", "not.jamforelsetal", "not.forsta_k3_aret"})


def apply_k3_disclosures(
  report: ArsredovisningData,
  k3: K3BuildContext,
  eligibility: AnnualReportEligibilityResult,
  profile: AnnualReportProfile,
  first_year: K3FirstYearStatus,
) -> list[DisclosureEvaluation]:
  """The K3 disclosure matrix, applied once the size class is known: the evaluation the completeness check and the editor read, the
  förvaltningsberättelse sections, the principle paragraphs (appended to note 1, also after a user's own text for the note: the
  matrix answer is where they are edited) and the notes. Notes are renumbered in document order; nothing references a note by
  number."""
  evaluations = evaluate_disclosures(
    DisclosureContext(
      framework="k3",
      size="larger" if eligibility["size_classification"] == "larger" else "smaller",
      facts=replace(k3.facts, public_company=profile["is_public_limited_company"]),
      answers=k3.answers,
      first_year=first_year,
    )
  )
  report["k3_disclosures"] = evaluations
  report["k3_first_year"] = first_year

  def printed(placement: DisclosurePlacement) -> list[tuple[DisclosureEvaluation, str]]:
    return [(each, each["content"]) for each in evaluations if each["placement"] == placement and each["status"] == "met" and each["content"]]

  report["k3_forvaltningsberattelse"] = [
    {"concept": each["concept"], "heading": each["title"], "text": content} for each, content in printed("management_report")
  ]

  notes = [cast(NoteEntry, dict(note)) for note in report["noter"]]
  principles = next((index for index, note in enumerate(notes) if note.get("key") == "redovisningsprinciper"), None)
  if principles is not None:
    notes[principles]["body"] = "\n\n".join([notes[principles]["body"], *(content for _, content in printed("principles"))])
  early: list[NoteEntry] = []
  late: list[NoteEntry] = []
  for each, content in printed("note"):
    (early if each["id"] in _NOTES_AFTER_PRINCIPLES else late).append({"number": 0, "title": each["title"], "body": content})
  after_principles = 0 if principles is None else principles + 1
  report["noter"] = [*notes[:after_principles], *early, *notes[after_principles:], *late]
  for number, note in enumerate(report["noter"], 1):
    note["number"] = number
  return evaluations


async def build_canonical_annual_report(
  session: AsyncSession,
  company_id: UUID,
  fiscal_period_id: UUID,
  *,
  stage: AnnualReportValidationStage = "draft",
  generated_at: str | None = None,
  include_ixbrl: bool = True,
  undertecknare: CertificateSigner | None = None,
  proposed_dividend: Decimal | None = None,
  today_iso: str | None = None,
) -> CanonicalAnnualReport:
  """Raises LookupError for a fiscal period that is not the company's. `undertecknare`, `proposed_dividend` and `today_iso` are the
  iXBRL input's options; `today_iso` also dates the validation."""
  built = await build_arsredovisning_report(session, company_id, fiscal_period_id)
  profile = await get_annual_report_profile(session, company_id, fiscal_period_id)
  signatures = [slot for slot in await list_signature_requests(session, company_id, fiscal_period_id) if slot["status"] != "declined"]
  employees = await repository.employment_windows(session, company_id)

  report = built.data
  report["signatures"] = [{"role": slot["role"], "name": slot["signer_name"], "signed_at": slot["signed_at"]} for slot in signatures]

  # The jämförelseår's manual figure lives on that period's narrative; without it a SIE-migrated company with no employees would
  # count as 0 last year and dodge the two-year ÅRL 1:3 § test.
  entity_type, previous = report["company"]["entity_type"], report["previous_period"]
  previous_override = await get_medelantal_override(session, company_id, UUID(previous["id"])) if previous else None
  # The aktiebok against the share count the aktiekapital note prints, for a form that keeps one.
  has_share_register = is_entity_type(entity_type) and keeps_share_register(entity_type)
  share_register = await corporate.load_share_capital_reconciliation(session, company_id) if has_share_register else None

  metrics = report_metrics(report, employees, previous_override)
  k3 = built.k3 if report["accounting_framework"] == "k3" else None
  scope: K3ScopeInput | None = None
  if k3:
    first_year = k3_first_year_status(k3.previous_year, has_previous_period=previous is not None, profile_answer=profile["previous_year_framework"])
    signals = temporary_difference_signals(k3.facts)
    scope = K3ScopeInput(first_year, signals.booked, signals.hints)
  eligibility = evaluate_annual_report_eligibility(
    entity_type=entity_type,
    framework=report["accounting_framework"],
    period_start=report["fiscal_period"]["period_start"],
    period_end=report["fiscal_period"]["period_end"],
    profile=profile,
    metrics=metrics,
    k3=scope,
  )
  apply_cash_flow_omission(report, eligibility, metrics, profile)
  if report["accounting_framework"] == "k3":
    # Released only for the form the K3 document is built for (the aktiebolag): any other form's K3 document stays watermarked.
    report["k3_release"] = "final" if k3_arsredovisning_released_for(entity_type) else "review_draft"
    if k3 and scope:
      apply_k3_disclosures(report, k3, eligibility, profile, scope.first_year)
  disclosures = _disclosure_state(report)
  validation = validate_annual_report_completeness(
    report=report,
    profile=profile,
    disclosures=disclosures,
    eligibility=eligibility,
    stage=stage,
    today_iso=today_iso,
    share_register=share_register,
  )

  ixbrl: dict[str, Any] | None = None
  # K3 gets its iXBRL input only while the K3 document is switched on (ixbrl/k3_release.py); off, a K3 version freezes no iXBRL.
  if include_ixbrl and (report["accounting_framework"] == "k2" or k3_ixbrl_enabled()):
    ixbrl = await closing.build_ixbrl_input(
      session,
      company_id,
      str(fiscal_period_id),
      undertecknare=undertecknare,
      proposed_dividend=proposed_dividend,
      today_iso=today_iso,
      # The report as amended above, with the statements it was built from: the iXBRL input builds no trial balance of its own.
      report=built,
      signature_requests=signatures,
      profile=profile,
    )
    mismatches = [
      issue
      for issue in validate_statement_integrity(report, _IxbrlStatements(ixbrl["rr"], ixbrl["br"], ixbrl["totals"]))
      if issue["code"] == "AR-IXBRL-STATEMENT-MISMATCH"
    ]
    if mismatches:
      validation = {
        **validation,
        "ok": False,
        "error_count": validation["error_count"] + len(mismatches),
        "issues": [*validation["issues"], *mismatches],
      }

  return {
    "schema_version": ANNUAL_REPORT_SCHEMA_VERSION,
    "generated_at": generated_at if generated_at is not None else to_js_value(datetime.now(UTC)),
    "company_id": str(company_id),
    "fiscal_period_id": str(fiscal_period_id),
    "entity_type": entity_type,
    "report": report,
    "framework_source": built.framework_source,
    "framework_confirmed": is_reliable_framework_source(built.framework_source),
    "profile": profile,
    "disclosures": disclosures,
    "eligibility": eligibility,
    "validation": validation,
    "ixbrl": ixbrl,
  }
