"""Closing services other modules import, re-exported from their submodules."""

from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing.accruals.accrual_detector import (
  build_accruals_proposal,
  propose_accrued_interest,
  propose_accrued_utility,
  propose_audit_fee,
  propose_manual_accrued,
  propose_manual_prepaid,
  propose_revenue_deferral,
  propose_vacation_liability_change,
)
from api.closing.accruals.auto_detect import detect_periodisering
from api.closing.asset_acquisition_type import ASSET_ACQUISITION_TYPES
from api.closing.asset_api import (
  ASSET_CATEGORIES,
  ASSET_DISPOSAL_TYPES,
  ASSET_DISPOSAL_VAT_TREATMENTS,
  DEPRECIATION_METHODS,
  AddComponentSchema,
  AssetGateError,
  AssetGateFailure,
  AssetViewSchema,
  ComponentFieldsSchema,
  CreateAssetSchema,
  DisposeAssetSchema,
  ReplaceComponentSchema,
  UpdateAssetSchema,
  UpdateComponentSchema,
  ValueAdjustmentSchema,
  asset_view,
  check_create_asset_gates,
  check_update_asset_gates,
  components_view,
  disposal_preview_view,
  load_posted_depreciation_asset_ids,
  replacement_preview_view,
  resolve_create_accounts,
  value_adjustment_preview_view,
)
from api.closing.asset_k2_account_guard import find_k2_excluded_account, k2_excluded_account_messages
from api.closing.asset_k3_components import validate_components
from api.closing.asset_opening_depreciation import AssetOpeningDepreciationInvalidError, validate_opening_depreciation
from api.closing.asset_register import (
  BAS_RANGES_BY_CATEGORY,
  DEFAULT_ACCOUNTS_BY_CATEGORY,
  AssetComponentsInvalidError,
  AssetCorrectionBlockedError,
  AssetDeleteBlockedError,
  AssetNotFoundError,
  AssetOwnDevelopmentAccountError,
  asset_delete_block_reason,
  default_accounts_for_category,
  in_bas_range,
  land_row_valid,
  plan_component_patch,
)
from api.closing.asset_service import create_asset, delete_never_posted_asset, dispose_asset, get_asset, has_posted_depreciation, list_assets, update_asset
from api.closing.bolagsskatt import calculate_bolagsskatt, get_booked_bolagsskatt, read_year_result
from api.closing.checklist import BokslutChecklistError, build_bokslut_checklist, set_checklist_item
from api.closing.deferred_tax import closing_deficit_of, post_deferred_tax
from api.closing.depreciation_postings import commit_annual_postings, propose_annual_postings
from api.closing.development_fund import build_development_fund_proposal
from api.closing.development_model import DEVELOPMENT_MODELS, DevelopmentModelRefusedError, DevelopmentModelSchema, get_development_model, set_development_model
from api.closing.dispositions_proposal import (
  ateforing_dispositions,
  avsattning_disposition,
  bolagsskatt_disposition,
  bolagsskatt_on_ledger,
  booked_tax_correction,
  build_dispositions_proposal,
  fond_uppraekning,
  load_disposition_state,
)
from api.closing.enskild_firma.egenavgifter import calculate_egenavgifter
from api.closing.loss_carryforward_proposal import propose_loss_carryforward
from api.closing.overavskrivningar import calculate_overavskrivningar, propose_overavskrivningar
from api.closing.periodiseringsfond import (
  SchablonintaktRateNotConfiguredError,
  get_periodiseringsfond_cohort_account,
  get_schablonintakt_rate,
  list_existing_periodiseringsfonder,
  propose_ateforing,
  propose_avsattning,
  resolve_schablonintakt_rate,
)
from api.closing.sarskild_loneskatt import calculate_sarskild_loneskatt
from api.closing.tax_adjustments import MEMBERSHIP_FEE_ACCOUNT, load_tax_adjustment_snapshot, save_tax_adjustments
from api.closing.tax_depreciation_election import (
  TaxDepreciationPeriodLockedError,
  TaxDepreciationValidationError,
  load_tax_depreciation_view,
  preview_tax_depreciation_election,
  save_tax_depreciation_election,
)
from api.closing.year_end_entries import compute_object_closing_balances, result_closing_entry_ids, year_end_chain_entry_ids
from api.common.zod import zod_output
from api.money import ORE_TOLERANCE, round_ore

if TYPE_CHECKING:
  from collections.abc import Mapping, Sequence

  from api.annual_report.bankid_signing import RequestSignaturesInput
  from api.annual_report.build_data import ArsredovisningBuild
  from api.annual_report.capabilities import AnnualReportCapabilities
  from api.annual_report.compliance_types import (
    AnnualReportEligibilityResult,
    AnnualReportFramework,
    AnnualReportProfile,
    AnnualReportValidationStage,
    AnnualReportVersionSummary,
    CanonicalAnnualReport,
    CertificateSigner,
  )
  from api.annual_report.file_service import ArsredovisningFileQuery
  from api.annual_report.ixbrl.validate.rules import PreflightResult
  from api.annual_report.narrative_service import NarrativeRow
  from api.annual_report.signature_service import SignatureRequest
  from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
  from api.closing.readiness import BokslutReadinessReport

__all__ = [
  "ORE_TOLERANCE",
  "compute_object_closing_balances",
  "result_closing_entry_ids",
  "round_ore",
  "year_end_chain_entry_ids",
  "MEMBERSHIP_FEE_ACCOUNT",
  "SchablonintaktRateNotConfiguredError",
  "ateforing_dispositions",
  "avsattning_disposition",
  "bolagsskatt_disposition",
  "bolagsskatt_on_ledger",
  "booked_tax_correction",
  "build_development_fund_proposal",
  "build_dispositions_proposal",
  "calculate_bolagsskatt",
  "calculate_egenavgifter",
  "calculate_overavskrivningar",
  "calculate_sarskild_loneskatt",
  "closing_deficit_of",
  "fond_uppraekning",
  "get_booked_bolagsskatt",
  "get_periodiseringsfond_cohort_account",
  "get_schablonintakt_rate",
  "list_existing_periodiseringsfonder",
  "load_disposition_state",
  "load_tax_adjustment_snapshot",
  "post_deferred_tax",
  "propose_ateforing",
  "propose_avsattning",
  "propose_loss_carryforward",
  "propose_overavskrivningar",
  "read_year_result",
  "resolve_schablonintakt_rate",
  "save_tax_adjustments",
  "BokslutChecklistError",
  "TaxDepreciationPeriodLockedError",
  "TaxDepreciationValidationError",
  "build_bokslut_checklist",
  "load_tax_depreciation_view",
  "preview_tax_depreciation_election",
  "save_tax_depreciation_election",
  "set_checklist_item",
  "update_asset",
  "propose_annual_postings",
  "list_assets",
  "has_posted_depreciation",
  "get_asset",
  "get_development_model",
  "set_development_model",
  "dispose_asset",
  "delete_never_posted_asset",
  "create_asset",
  "commit_annual_postings",
  "ASSET_ACQUISITION_TYPES",
  "ASSET_CATEGORIES",
  "ASSET_DISPOSAL_TYPES",
  "ASSET_DISPOSAL_VAT_TREATMENTS",
  "AddComponentSchema",
  "AssetComponentsInvalidError",
  "AssetCorrectionBlockedError",
  "AssetDeleteBlockedError",
  "AssetGateError",
  "AssetGateFailure",
  "AssetNotFoundError",
  "AssetOpeningDepreciationInvalidError",
  "AssetOwnDevelopmentAccountError",
  "AssetViewSchema",
  "BAS_RANGES_BY_CATEGORY",
  "ComponentFieldsSchema",
  "CreateAssetSchema",
  "DEFAULT_ACCOUNTS_BY_CATEGORY",
  "DEPRECIATION_METHODS",
  "DEVELOPMENT_MODELS",
  "DevelopmentModelRefusedError",
  "DevelopmentModelSchema",
  "DisposeAssetSchema",
  "ReplaceComponentSchema",
  "UpdateAssetSchema",
  "UpdateComponentSchema",
  "ValueAdjustmentSchema",
  "asset_delete_block_reason",
  "asset_view",
  "build_accruals_proposal",
  "check_create_asset_gates",
  "check_update_asset_gates",
  "components_view",
  "default_accounts_for_category",
  "detect_periodisering",
  "disposal_preview_view",
  "find_k2_excluded_account",
  "in_bas_range",
  "k2_excluded_account_messages",
  "land_row_valid",
  "load_posted_depreciation_asset_ids",
  "plan_component_patch",
  "propose_accrued_interest",
  "propose_accrued_utility",
  "propose_audit_fee",
  "propose_manual_accrued",
  "propose_manual_prepaid",
  "propose_revenue_deferral",
  "propose_vacation_liability_change",
  "replacement_preview_view",
  "resolve_create_accounts",
  "validate_components",
  "validate_opening_depreciation",
  "value_adjustment_preview_view",
]


def run_preflight_checks(input_: "Mapping[str, Any]", today_iso: str | None = None) -> "PreflightResult":
  """The årsredovisning iXBRL preflight, live or on a locked version's input."""
  from api.annual_report.ixbrl.validate import rules

  return rules.run_preflight_checks(input_, today_iso)


async def build_canonical_annual_report(
  session: AsyncSession,
  company_id: UUID,
  fiscal_period_id: str,
  *,
  stage: "AnnualReportValidationStage" = "draft",
  include_ixbrl: bool = True,
  undertecknare: "CertificateSigner | None" = None,
  proposed_dividend: Decimal | None = None,
  generated_at: str | None = None,
  today_iso: str | None = None,
) -> "CanonicalAnnualReport":
  # The model imports the report builder, which imports this module.
  from api.annual_report import model

  return await model.build_canonical_annual_report(
    session,
    company_id,
    UUID(fiscal_period_id),
    stage=stage,
    include_ixbrl=include_ixbrl,
    undertecknare=undertecknare,
    proposed_dividend=proposed_dividend,
    generated_at=generated_at,
    today_iso=today_iso,
  )


def annual_report_content_hash(model: "CanonicalAnnualReport") -> str:
  from api.annual_report import version_service

  return version_service.annual_report_content_hash(model)


async def build_ixbrl_input(
  session: AsyncSession,
  company_id: UUID,
  fiscal_period_id: str,
  *,
  undertecknare: "CertificateSigner | None" = None,
  proposed_dividend: Decimal | None = None,
  today_iso: str | None = None,
  report: "ArsredovisningBuild | None" = None,
  signature_requests: "Sequence[SignatureRequest] | None" = None,
  profile: "AnnualReportProfile | None" = None,
) -> dict[str, Any]:
  """ixbrl/build-input.ts buildIxbrlInput: the live draft's IxbrlArsredovisningInput, its keys in snake_case (period {start, end},
  entry_point_id, warnings, ...); rr and br are the mapping's ConceptAmounts and totals its StatementTotals. `report`,
  `signature_requests` and `profile` are what the canonical model already read, so the documents cannot diverge."""
  from api.annual_report.ixbrl import build_input

  return cast(
    dict[str, Any],
    await build_input.build_ixbrl_input(
      session,
      company_id,
      UUID(fiscal_period_id),
      undertecknare=undertecknare,
      proposed_dividend=proposed_dividend,
      today_iso=today_iso,
      report=report,
      signature_requests=signature_requests,
      profile=profile,
    ),
  )


async def get_version_ixbrl_input(session: AsyncSession, company_id: UUID, fiscal_period_id: str, version_id: str) -> dict[str, Any] | None:
  from api.annual_report import version_ixbrl

  return await version_ixbrl.get_version_ixbrl_input(session, company_id, UUID(fiscal_period_id), UUID(version_id))


def generate_ixbrl_document(ixbrl: Any) -> Any:
  """The {xhtml, warnings} of a model's iXBRL input, live or from a locked version, K2 or K3 by its entry point."""
  from api.annual_report.ixbrl.document import generate

  return generate.generate_ixbrl_document(ixbrl)


def get_annual_report_capabilities(
  entity_type: str, framework: "AnnualReportFramework", eligibility: "AnnualReportEligibilityResult | None" = None
) -> "AnnualReportCapabilities":
  # Imported here: loading the package before api.common closes an import cycle in api.common.dates.
  from api.annual_report import capabilities

  return capabilities.get_annual_report_capabilities(entity_type, framework, eligibility)


def compliance_response_data(model: "CanonicalAnnualReport") -> dict[str, Any]:
  """The compliance GET body's `data`."""
  from api.annual_report import workflow_service

  return workflow_service.compliance_response_data(model)


def compliance_update_schema() -> Any:
  """The compliance PATCH body."""
  from api.annual_report import schemas

  return schemas.ComplianceUpdateSchema


def narrative_update_schema() -> Any:
  """The narrative POST body."""
  from api.annual_report import schemas

  return schemas.NarrativeUpdateSchema


def signature_transition_schema() -> Any:
  """The signature PATCH body."""
  from api.annual_report import schemas

  return schemas.SignatureTransitionSchema


def signatory_create_schema() -> Any:
  """The signatures POST body."""
  from api.annual_report import schemas

  return schemas.SignatoryCreateSchema


def version_create_schema() -> Any:
  """The versions POST body."""
  from api.annual_report import schemas

  return schemas.VersionCreateSchema


# The workflow's writes take the parsed body of their schema, or its plain values.


async def update_arsredovisning_compliance(ctx: "OperationContext", fiscal_period_id: str, body: Any, *, dry_run: bool = False) -> "OperationOutcome":
  from api.annual_report import workflow_service

  return await workflow_service.update_arsredovisning_compliance(ctx, fiscal_period_id, zod_output(body), dry_run=dry_run)


async def update_arsredovisning_narrative(ctx: "OperationContext", fiscal_period_id: str, body: Any, *, dry_run: bool = False) -> "OperationOutcome":
  from api.annual_report import workflow_service

  return await workflow_service.update_arsredovisning_narrative(ctx, fiscal_period_id, zod_output(body), dry_run=dry_run)


async def record_arsredovisning_signature(
  ctx: "OperationContext", fiscal_period_id: str, signature_id: str, body: Any, *, dry_run: bool = False
) -> "OperationOutcome":
  from api.annual_report import workflow_service

  return await workflow_service.record_arsredovisning_signature(ctx, fiscal_period_id, signature_id, zod_output(body), dry_run=dry_run)


async def remove_arsredovisning_signatory(ctx: "OperationContext", fiscal_period_id: str, signature_id: str, *, dry_run: bool = False) -> "OperationOutcome":
  from api.annual_report import workflow_service

  return await workflow_service.remove_arsredovisning_signatory(ctx, fiscal_period_id, signature_id, dry_run=dry_run)


async def add_arsredovisning_signatory(ctx: "OperationContext", fiscal_period_id: str, body: Any, *, dry_run: bool = False) -> "OperationOutcome":
  from api.annual_report import workflow_service

  return await workflow_service.add_arsredovisning_signatory(ctx, fiscal_period_id, zod_output(body), dry_run=dry_run)


async def create_arsredovisning_version(
  ctx: "OperationContext", fiscal_period_id: str, body: Any, *, dry_run: bool = False, expected_content_hash: str | None = None
) -> "OperationOutcome":
  """Success data is the frozen version (the route answers 201)."""
  from api.annual_report import workflow_service

  return await workflow_service.create_arsredovisning_version(
    ctx, fiscal_period_id, zod_output(body), dry_run=dry_run, expected_content_hash=expected_content_hash
  )


async def get_arsredovisning_ixbrl_file(ctx: "OperationContext", input_: "ArsredovisningFileQuery", *, lease_live_read: bool = True) -> "OperationOutcome":
  # The file service imports the report builder, which imports this module.
  from api.annual_report import file_service

  return await file_service.get_arsredovisning_ixbrl_file(ctx, input_, lease_live_read=lease_live_read)


async def validate_arsredovisning_ixbrl(ctx: "OperationContext", input_: "ArsredovisningFileQuery") -> "OperationOutcome":
  from api.annual_report import file_service

  return await file_service.validate_arsredovisning_ixbrl(ctx, input_)


async def get_arsredovisning_pdf_file(ctx: "OperationContext", input_: "ArsredovisningFileQuery", *, lease_live_read: bool = True) -> "OperationOutcome":
  from api.annual_report import file_service

  return await file_service.get_arsredovisning_pdf_file(ctx, input_, lease_live_read=lease_live_read)


async def get_narrative(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> "NarrativeRow | None":
  from api.annual_report import narrative_service

  return await narrative_service.get_narrative(session, company_id, UUID(fiscal_period_id))


async def list_signature_requests(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> "list[SignatureRequest]":
  from api.annual_report import signature_service

  return await signature_service.list_signature_requests(session, company_id, UUID(fiscal_period_id))


async def list_annual_report_versions(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> "list[AnnualReportVersionSummary]":
  from api.annual_report import version_service

  return await version_service.list_annual_report_versions(session, company_id, UUID(fiscal_period_id))


async def build_bokslut_readiness_report(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> "BokslutReadinessReport":
  # Its EF preview reads api.tax, which imports this module.
  from api.closing import readiness

  return await readiness.build_bokslut_readiness_report(session, company_id, user_id, fiscal_period_id)


async def request_arsredovisning_signatures(ctx: "OperationContext", input_: "RequestSignaturesInput", *, dry_run: bool) -> "OperationOutcome":
  """Send a locked version to its board for BankID signing."""
  from api.annual_report import bankid_signing

  return await bankid_signing.request_arsredovisning_signatures(ctx, input_, dry_run=dry_run)
