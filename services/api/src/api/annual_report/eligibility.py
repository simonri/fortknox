"""Whether the selected framework may be used and what Fortknox can file (src/lib/bokslut/arsredovisning/eligibility.ts)."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import NamedTuple

from api.annual_report.compliance_types import (
  AnnualReportComplianceIssue,
  AnnualReportEligibilityResult,
  AnnualReportFramework,
  AnnualReportMetricsYear,
  AnnualReportProfile,
  AnnualReportSizeMetrics,
  K2ReliefRule,
  SizeClassification,
  compliance_issue,
)
from api.annual_report.disclosures.types import K3FirstYearStatus
from api.annual_report.ixbrl.k3_release import k3_ixbrl_enabled
from api.companies.entity_type import (
  is_entity_type,
  prepares_arsredovisning,
  requires_auditor_regardless_of_size,
  supports_accounting_framework,
  supports_ixbrl,
)
from api.money import to_double

type Issues = list[AnnualReportComplianceIssue]


class SizeThresholds(NamedTuple):
  employees: int
  balance_sheet_total: int
  net_revenue: int


LARGE_COMPANY_THRESHOLDS = SizeThresholds(employees=50, balance_sheet_total=40_000_000, net_revenue=80_000_000)
K2_RELIEF_THRESHOLDS = SizeThresholds(employees=3, balance_sheet_total=1_500_000, net_revenue=3_000_000)

_WITH_AN_ADVISER = "Upprätta årsredovisningen med redovisningskonsult eller revisor."
_ANSWER_THE_QUESTION = "Besvara frågan i avsnittet Omfattning och regelverk."
_CHECK_THE_COMPARISON_YEAR = "Kontrollera jämförelseårets balansomslutning, nettoomsättning och medelantal anställda."


@dataclass(frozen=True)
class K3ScopeInput:
  """What the K3 scope checks read from the books and the framework records (model.py)."""

  first_year: K3FirstYearStatus
  # Deferred tax recorded in the books (facts.py temporary_difference_signals).
  deferred_tax_booked: Sequence[str]
  # Assets that often carry temporary differences.
  temporary_difference_hints: Sequence[str]


def _issue(code: str, message: str, remediation: str | None = None) -> AnnualReportComplianceIssue:
  return compliance_issue(code, "error", "scope", message, remediation)


def _exceeded_count(year: AnnualReportMetricsYear, thresholds: SizeThresholds) -> int | None:
  values = (year["employees"], year["balance_sheet_total"], year["net_revenue"])
  known = [to_double(value) for value in values if value is not None]
  if len(known) < len(values):
    return None
  return sum(value > threshold for value, threshold in zip(known, thresholds, strict=True))


def _size_classification(metrics: AnnualReportSizeMetrics) -> SizeClassification:
  if not metrics["previous"]:
    return "smaller"
  current = _exceeded_count(metrics["current"], LARGE_COMPANY_THRESHOLDS)
  previous = _exceeded_count(metrics["previous"], LARGE_COMPANY_THRESHOLDS)
  if current is None or previous is None:
    return "unknown"
  return "larger" if current > 1 and previous > 1 else "smaller"


def _relief_classification(metrics: AnnualReportSizeMetrics) -> K2ReliefRule:
  if not metrics["previous"]:
    return "eligible"
  current = _exceeded_count(metrics["current"], K2_RELIEF_THRESHOLDS)
  previous = _exceeded_count(metrics["previous"], K2_RELIEF_THRESHOLDS)
  if current is None or previous is None:
    return "unknown"
  return "eligible" if current <= 1 or previous <= 1 else "not_eligible"


def _require_answer(issues: Issues, value: bool | None, code: str, label: str) -> None:
  if value is None:
    issues.append(_issue(code, f"{label} är inte besvarad.", _ANSWER_THE_QUESTION))


def uses_new_k2_restrictions(period_start: str, period_end: str) -> bool:
  return period_start > "2025-12-31" or (period_start > "2025-06-30" and period_end >= "2026-12-31")


def _k3_scope_issues(issues: Issues, profile: AnnualReportProfile, size: SizeClassification, k3: K3ScopeInput | None) -> None:
  """The scope Fortknox K3 document covers: a mindre aktiebolag (K3 for större företag is not built), a year that is not the first
  K3 year after K2 (K3 kapitel 35: the transition is not built), and no temporary differences beyond obeskattade reserver (K3
  kapitel 29: deferred tax is not built). Everything outside it fails closed with a stable code; an unanswered question is a
  blocker, never a no."""
  _require_answer(
    issues,
    profile["securities_traded_on_regulated_market"],
    "AR-K3-LISTED-UNKNOWN",
    "Om värdepapper som bolaget självt har gett ut är upptagna till handel på en reglerad marknad",
  )
  _require_answer(issues, profile["is_public_limited_company"], "AR-K3-PUBLIC-UNKNOWN", "Om bolaget är publikt")

  if profile["securities_traded_on_regulated_market"] is True or size == "larger":
    issues.append(
      _issue(
        "AR-K3-STORRE-UNSUPPORTED",
        "Bolaget är ett större företag enligt ÅRL 1 kap. 3 §. Fortknox K3-dokument omfattar ännu bara mindre företag: ett större företag "
        + "ska bland annat ha kassaflödesanalys och fler noter (ÅRL 5 kap. 25-48 §§).",
        _WITH_AN_ADVISER,
      )
    )
  elif size == "unknown":
    issues.append(
      _issue(
        "AR-K3-SIZE-UNKNOWN",
        "Storleksklassificeringen kan inte avgöras eftersom ett eller flera jämförelsetal saknas, och Fortknox K3-dokument omfattar bara " + "mindre företag.",
        _CHECK_THE_COMPARISON_YEAR,
      )
    )

  first_year = k3.first_year if k3 else "unknown"
  if first_year == "after_k2":
    issues.append(
      _issue(
        "AR-K3-FIRST-YEAR-UNSUPPORTED",
        "Föregående räkenskapsår upprättades enligt K2, så det här är första året bolaget tillämpar K3. Övergången kräver omräkning av "
        + "ingångsbalansen och jämförelsetalen och särskilda noter (K3 kapitel 35), som Fortknox ännu inte stöder.",
        "Upprätta årsredovisningen för övergångsåret med redovisningskonsult eller revisor.",
      )
    )
  elif first_year == "unknown":
    issues.append(
      _issue(
        "AR-K3-FIRST-YEAR-UNKNOWN",
        "Det går inte att avgöra om det här är första året bolaget tillämpar K3.",
        "Ange i avsnittet Omfattning och regelverk vilket regelverk föregående årsredovisning upprättades enligt, eller att bolaget inte "
        + "har upprättat någon tidigare.",
      )
    )

  booked = k3.deferred_tax_booked if k3 else ()
  if booked or profile["has_other_temporary_differences"] is True:
    issues.append(
      _issue(
        "AR-K3-TEMPORARY-DIFFERENCES-UNSUPPORTED",
        f"Bokföringen visar uppskjuten skatt ({'; '.join(booked)}). Fortknox K3-dokument redovisar ännu inte uppskjuten skatt på andra "
        + "temporära skillnader än obeskattade reserver (K3 kapitel 29)."
        if booked
        else "Bolaget har temporära skillnader utöver obeskattade reserver. Fortknox K3-dokument redovisar ännu inte uppskjuten skatt på "
        + "dem (K3 kapitel 29).",
        _WITH_AN_ADVISER,
      )
    )
  elif profile["has_other_temporary_differences"] is None:
    hints = k3.temporary_difference_hints if k3 else ()
    issues.append(
      _issue(
        "AR-K3-TEMPORARY-DIFFERENCES-UNKNOWN",
        "Det är inte besvarat om bolaget har temporära skillnader utöver obeskattade reserver, till exempel skillnader mellan bokförda och "
        + "skattemässiga värden på byggnader (K3 kapitel 29)."
        + (f" Att kontrollera: {'; '.join(hints)}." if hints else ""),
        _ANSWER_THE_QUESTION,
      )
    )


def _form_issues(issues: Issues, entity_type: str, framework: AnnualReportFramework, profile: AnnualReportProfile) -> None:
  # The form's profile says whether the product prepares an årsredovisning for it; an unknown form is a blocker, never an
  # aktiebolag by default.
  if not is_entity_type(entity_type) or not prepares_arsredovisning(entity_type):
    issues.append(
      _issue(
        "AR-SCOPE-ENTITY",
        "Fortknox årsredovisningsflöde stöder inte den här företagsformen ännu.",
        "Använd rätt årsboksluts- eller deklarationsflöde för företagsformen.",
      )
    )
    return
  # An ekonomisk förening prepares an årsredovisning every year (BFL 6 kap. 1 §) with medlemsinsatser and förlagsinsatser as
  # separate posts under bundet eget kapital (ÅRL 3 kap. 10 b §), the ÅRL 6 kap. 3 § member disclosures, a föreningsstämma
  # instead of an årsstämma (EFL 6 kap.) and a mandatory revisionsberättelse (EFL 8 kap. 1 §). The K2 document carries all of
  # that; the K3 equity statement is still shaped for the aktiebolag, so K3 fails closed for the form.
  if framework == "k3" and not supports_accounting_framework(entity_type, "K3"):
    issues.append(
      _issue(
        "AR-SCOPE-ENTITY-FRAMEWORK",
        "Fortknox K3-dokument för ekonomisk förening är inte färdigt: förändringen i eget kapital följer aktiebolagets uppställning.",
        "Välj K2 (BFNAR 2016:10) om föreningen är ett mindre företag, annars upprätta K3-årsredovisningen med hjälp av " + "redovisningskonsult eller revisor.",
      )
    )
  # An unanswered profile (None) is not an answer: the form always needs the revisionsberättelse, so only an explicit True clears
  # the check.
  if requires_auditor_regardless_of_size(entity_type) and profile["auditor_report_required"] is not True:
    issues.append(
      _issue(
        "AR-AUDITOR-REQUIRED-FORENING",
        "En ekonomisk förening ska alltid ha minst en revisor och revisionsberättelsen är en del av årsredovisningspaketet (EFL 8 kap. "
        + "1 §, ÅRL 8 kap. 3 §).",
        "Markera att revisionsberättelse krävs i grunduppgifterna.",
      )
    )


def _parent_company_issues(issues: Issues, profile: AnnualReportProfile) -> None:
  if profile["parent_group_size"] is None:
    issues.append(_issue("AR-K2-GROUP-SIZE-UNKNOWN", "Koncernens storlek är inte angiven."))
  if profile["prepares_consolidated_accounts"] is None:
    issues.append(_issue("AR-K2-CONSOLIDATION-UNKNOWN", "Det är inte angivet om koncernredovisning upprättas."))
  if profile["parent_group_size"] == "large":
    issues.append(_issue("AR-K2-LARGE-GROUP", "Moderföretag i en större koncern får inte tillämpa K2.", "Välj K3."))
  if profile["prepares_consolidated_accounts"]:
    issues.append(_issue("AR-K2-CONSOLIDATED", "Ett moderföretag som upprättar koncernredovisning får inte upprätta årsredovisningen enligt K2.", "Välj K3."))


def _new_k2_restriction_issues(issues: Issues, profile: AnnualReportProfile, relief: K2ReliefRule) -> None:
  for value, code, label in (
    (profile["has_foreign_branch"], "AR-K2-FOREIGN-BRANCH", "filial i utlandet"),
    (profile["has_crypto_assets"], "AR-K2-CRYPTO", "kryptotillgångar som omfattas av K2-begränsningen"),
    (profile["has_share_based_payments"], "AR-K2-SHARE-PAYMENT", "aktierelaterade ersättningar"),
    (profile["has_convertible_debt"], "AR-K2-CONVERTIBLE", "emitterade sammansatta finansiella instrument"),
  ):
    _require_answer(issues, value, f"{code}-UNKNOWN", f"Om bolaget har {label}")
    if value:
      issues.append(_issue(code, f"Bolaget har {label} och får därför inte tillämpa K2 för det här räkenskapsåret.", "Välj K3."))

  if relief == "eligible":
    return
  building_share = profile["building_revenue_share_pct"]
  if building_share is None:
    issues.append(_issue("AR-K2-PROPERTY-UNKNOWN", "Andelen nettoomsättning från byggnader är inte angiven."))
  elif to_double(building_share) >= 75:
    issues.append(
      _issue(
        "AR-K2-PROPERTY",
        "Minst 75 procent av nettoomsättningen kommer normalt från byggnader och bolaget omfattas inte av lättnadsregeln.",
        "Välj K3.",
      )
    )
  _require_answer(issues, profile["has_material_deferred_tax"], "AR-K2-DEFERRED-TAX-UNKNOWN", "Om bolaget normalt har en väsentlig uppskjuten skatteskuld")
  if profile["has_material_deferred_tax"]:
    issues.append(
      _issue(
        "AR-K2-DEFERRED-TAX",
        "Bolaget har normalt en väsentlig uppskjuten skatteskuld och omfattas inte av lättnadsregeln.",
        "Välj K3.",
      )
    )


def _k2_scope_issues(issues: Issues, profile: AnnualReportProfile, size: SizeClassification, relief: K2ReliefRule, period_start: str, period_end: str) -> None:
  _require_answer(issues, profile["is_public_limited_company"], "AR-K2-PUBLIC-UNKNOWN", "Om bolaget är publikt")
  _require_answer(
    issues,
    profile["securities_traded_on_regulated_market"],
    "AR-K2-LISTED-UNKNOWN",
    "Om värdepapper som bolaget självt har gett ut är upptagna till handel på en reglerad marknad",
  )
  _require_answer(issues, profile["is_parent_company"], "AR-K2-PARENT-UNKNOWN", "Om bolaget är moderföretag")
  if profile["is_public_limited_company"]:
    issues.append(_issue("AR-K2-PUBLIC", "Publika aktiebolag får inte tillämpa K2.", "Välj K3."))
  if profile["securities_traded_on_regulated_market"]:
    issues.append(_issue("AR-K2-LISTED", "Noterade företag är större företag och får inte tillämpa K2.", "Välj K3."))
  if size == "larger":
    issues.append(_issue("AR-K2-LARGE", "Bolaget klassificeras som ett större företag enligt ÅRL.", "Välj K3."))
  if size == "unknown":
    issues.append(
      _issue(
        "AR-K2-SIZE-UNKNOWN",
        "Storleksklassificeringen kan inte avgöras eftersom ett eller flera jämförelsetal saknas.",
        _CHECK_THE_COMPARISON_YEAR,
      )
    )
  if profile["is_parent_company"]:
    _parent_company_issues(issues, profile)
  if uses_new_k2_restrictions(period_start, period_end):
    _new_k2_restriction_issues(issues, profile, relief)


def _digital_issues(entity_type: str, framework: AnnualReportFramework, profile: AnnualReportProfile) -> Issues:
  issues: Issues = []
  if is_entity_type(entity_type) and prepares_arsredovisning(entity_type) and not supports_ixbrl(entity_type):
    issues.append(
      _issue(
        "AR-DIGITAL-ENTITY",
        "Fortknox digitala Bolagsverket-flöde och iXBRL-taxonomi (K2 aktiebolag) täcker inte ekonomiska föreningar.",
        "Skriv ut PDF-paketet och lämna in årsredovisning och revisionsberättelse till Bolagsverket enligt deras anvisningar för " + "ekonomiska föreningar.",
      )
    )
  # K3 files digitally only once its iXBRL document is switched on (FORTKNOX_K3_IXBRL_ENABLED). Until then the copy says what is
  # and is not possible, and points at no paper flow: paper for K3 opens with the reviewed K3 document, not before.
  if framework == "k3" and not k3_ixbrl_enabled():
    issues.append(
      _issue(
        "AR-DIGITAL-FRAMEWORK",
        "Fortknox kan ännu inte lämna in en K3-årsredovisning digitalt: K3-dokumentet finns som PDF för granskning, men inget "
        + "iXBRL-dokument skapas för det än.",
        "Inlämningen av K3-årsredovisningar öppnas när K3-dokumentet har granskats och godkänts. Den som behöver lämna in innan dess gör "
        + "det med ett annat program eller med hjälp av redovisningskonsult eller revisor.",
      )
    )
  if profile["auditor_report_required"] is None:
    issues.append(
      _issue(
        "AR-DIGITAL-AUDIT-UNKNOWN",
        "Det är inte bekräftat om en revisionsberättelse krävs.",
        "Hämta grunduppgifter från Bolagsverket eller bekräfta uppgiften manuellt.",
      )
    )
  elif profile["auditor_report_required"]:
    # Supported since the revisor package: the årsredovisning goes up as arsredovisning_kompletteras with the revisorspåteckning,
    # and the revisionsberättelse follows as its own handling (Bolagsverket API 2.1). What the påteckning needs (a revisor in the
    # roster, its date, the opinion) is known only after the board signed, so the iXBRL preflight checks it at filing, not this
    # lock-time gate.
    issues.append(
      compliance_issue(
        "AR-DIGITAL-AUDIT",
        "info",
        "filing",
        "Revisionsberättelsen lämnas in separat: årsredovisningen laddas upp med revisorspåteckningen och revisorn meddelas att "
        + "revisionsberättelsen ska kompletteras.",
        "Lägg till revisorn bland undertecknarna och registrera påteckningen när revisionsberättelsen har lämnats.",
      )
    )
  return issues


def _no_errors(issues: Issues) -> bool:
  return all(issue["severity"] != "error" for issue in issues)


def evaluate_annual_report_eligibility(
  *,
  entity_type: str,
  framework: AnnualReportFramework,
  period_start: str,
  period_end: str,
  profile: AnnualReportProfile,
  metrics: AnnualReportSizeMetrics,
  k3: K3ScopeInput | None = None,
) -> AnnualReportEligibilityResult:
  """Evaluate framework and current Fortknox filing support. The function is deliberately conservative: missing legal facts
  produce blockers instead of being treated as false. `k3` is read for K3 only; None means nothing is known, so the K3 checks fail
  closed."""
  issues: Issues = []
  size = _size_classification(metrics)
  relief = _relief_classification(metrics)

  _form_issues(issues, entity_type, framework, profile)
  _require_answer(issues, profile["is_in_liquidation"], "AR-SCOPE-LIQUIDATION-UNKNOWN", "Om bolaget är i likvidation")
  if profile["is_in_liquidation"]:
    issues.append(
      _issue(
        "AR-SCOPE-LIQUIDATION",
        "Årsredovisningar under likvidation kräver särskilda värderings- och uppställningsregler som Fortknox ännu inte stöder.",
        "Upprätta årsredovisningen med hjälp av redovisningskonsult eller revisor.",
      )
    )
  if framework == "k2":
    _k2_scope_issues(issues, profile, size, relief, period_start, period_end)
  if framework == "k3":
    _k3_scope_issues(issues, profile, size, k3)
  if profile["reporting_currency"] != "SEK":
    issues.append(
      _issue(
        "AR-SCOPE-CURRENCY",
        "Fortknox årsredovisningsflöde stöder ännu endast SEK som redovisningsvaluta.",
        "Upprätta årsredovisningen i ett system som stöder euro som redovisningsvaluta.",
      )
    )

  digital_issues = [*issues, *_digital_issues(entity_type, framework, profile)]
  return {
    "k2_eligible": framework == "k2" and _no_errors(issues),
    "digital_filing_eligible": _no_errors(digital_issues),
    "size_classification": size,
    "k2_relief_rule": relief,
    "issues": issues,
    "digital_issues": digital_issues,
  }
