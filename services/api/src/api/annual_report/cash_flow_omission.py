"""When a K3 årsredovisning may leave out the kassaflödesanalys (src/lib/bokslut/arsredovisning/cash-flow-omission.ts).

Law (verified via .claude/skills/swedish-financial-reporting, references/arsredovisning-structure.md section 7, and SKILL.md
"Större företag"; swedish-year-end-closing references/legal-framework.md):
- ÅRL 2 kap. 1 § andra stycket: a större företag always includes a kassaflödesanalys in its årsredovisning.
- BFNAR 2012:1 (K3) kap. 7: mandatory for större företag, voluntary for mindre företag.
- ÅRL 1 kap. 3 § första stycket 4: större företag is a company whose securities are admitted to trading on a regulated market,
  or one that exceeded more than one of >50 average employees, >40 MSEK balansomslutning, >80 MSEK nettoomsättning in EACH of the
  two most recent fiscal years.
- ÅRL 2 kap. 1 § andra stycket also requires one of every bostadsrättsförening whatever its size (K3 kapitel 38): the form's
  profile says so (cash_flow_statement_requirement 'always').

The product determines the size classification itself (eligibility.py), but only from figures it holds. When either year's
figures are missing or the listed-securities question is unanswered, the omission needs the user's explicit confirmation that the
company is not a större företag; a determined större företag can never omit the statement.
"""

from typing import Literal

from api.annual_report.compliance_types import AnnualReportComplianceIssue, AnnualReportFramework, AnnualReportSizeMetrics, SizeClassification, compliance_issue
from api.annual_report.types import CashFlowOmissionRule, CashFlowOmissionState


def cash_flow_omission_rule(
  *,
  framework: AnnualReportFramework,
  size_classification: SizeClassification,
  metrics: AnnualReportSizeMetrics,
  securities_traded_on_regulated_market: bool | None,
  form_requirement: Literal["always", "larger"] | None = None,
) -> CashFlowOmissionRule:
  """`form_requirement` is the form's own (cash_flow_statement_requirement): 'always' allows no omission."""
  # K2 never carries a kassaflödesanalys in this product; nothing to omit.
  if framework != "k3" or form_requirement == "always" or securities_traded_on_regulated_market is True or size_classification == "larger":
    return "forbidden"
  # eligibility.py classifies a missing jämförelseår as 'smaller'. That is right for a company's first year but not for a
  # company whose earlier years were kept in another system, which the product cannot tell apart, so a missing previous year
  # needs the user's word.
  if size_classification == "smaller" and metrics["previous"] is not None and securities_traded_on_regulated_market is False:
    return "allowed"
  return "requires_confirmation"


def resolve_cash_flow_omission(*, rule: CashFlowOmissionRule, requested: bool, confirmed: bool, required_by_form: bool = False) -> CashFlowOmissionState:
  """`required_by_form`: the form always carries the statement (a bostadsrättsförening)."""
  omitted = requested and (rule == "allowed" or (rule == "requires_confirmation" and confirmed))
  state: CashFlowOmissionState = {"rule": rule, "requested": requested, "confirmed": confirmed, "omitted": omitted}
  if required_by_form:
    state["required_by_form"] = True
  return state


def cash_flow_omission_issues(state: CashFlowOmissionState | None) -> list[AnnualReportComplianceIssue]:
  """Completeness issues for the omission choice. A request the law or the missing confirmation does not allow is not honoured
  (the statement stays in the document), and the user is told why."""
  if not state or not state["requested"] or state["omitted"]:
    return []
  if state["rule"] == "forbidden":
    return [
      compliance_issue(
        "AR-K3-CASHFLOW-REQUIRED",
        "warning",
        "statements",
        "En bostadsrättsförening ska alltid ha en kassaflödesanalys i årsredovisningen (ÅRL 2 kap. 1 §). Valet att utelämna den tillämpas inte."
        if state.get("required_by_form")
        else "Bolaget är ett större företag enligt ÅRL 1 kap. 3 §, så kassaflödesanalysen måste ingå (ÅRL 2 kap. 1 §). "
        + "Valet att utelämna den tillämpas inte.",
        'Avmarkera "Utelämna kassaflödesanalys" och spara texten.',
      )
    ]
  return [
    compliance_issue(
      "AR-K3-CASHFLOW-CONFIRMATION-MISSING",
      "warning",
      "statements",
      "Kassaflödesanalysen ingår fortfarande: storleken enligt ÅRL 1 kap. 3 § kan inte avgöras från bokföringen och är inte bekräftad.",
      "Bekräfta att bolaget inte är ett större företag under Kassaflödesanalys och spara texten.",
    )
  ]
