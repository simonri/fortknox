"""The canonical årsredovisning (src/lib/bokslut/arsredovisning/model.ts). closing.api.03 ports the rest; the omission of the
kassaflödesanalys is here for closing.api.02's cash_flow_omission.py."""

from api.annual_report.build_data import K3_CASH_FLOW_FAILED_WARNING, K3_CASH_FLOW_TAX_ALLOCATION_WARNING, k3_contents_notice
from api.annual_report.cash_flow_omission import cash_flow_omission_rule, resolve_cash_flow_omission
from api.annual_report.compliance_types import AnnualReportEligibilityResult, AnnualReportProfile, AnnualReportSizeMetrics
from api.annual_report.types import ArsredovisningData, CashFlowOmissionState
from api.companies.entity_type import cash_flow_statement_requirement, is_entity_type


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
