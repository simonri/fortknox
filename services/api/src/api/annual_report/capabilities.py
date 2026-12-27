"""What the product can hand the user for an årsredovisning (src/lib/bokslut/arsredovisning/capabilities.ts)."""

from typing import Literal, TypedDict

from api.annual_report.compliance_types import AnnualReportEligibilityResult, AnnualReportFramework
from api.annual_report.ixbrl.k3_release import k3_ixbrl_enabled
from api.annual_report.k3_release import k3_arsredovisning_released_for, k3_document_covers_form
from api.common.public_flags import flag_enabled
from api.companies.entity_type import is_entity_type, prepares_arsredovisning, supports_ixbrl
from api.settings import settings


class PaperCapability(TypedDict):
  enabled: bool
  delivery: Literal["post"]
  reason: str | None


class IxbrlPreviewCapability(TypedDict):
  enabled: bool
  reason: str | None


class ConnectedFilingCapability(TypedDict):
  enabled: bool
  release_gate_open: bool
  reason: str | None


class AnnualReportCapabilities(TypedDict):
  paper: PaperCapability
  ixbrl_preview: IxbrlPreviewCapability
  connected_filing: ConnectedFilingCapability


_FORM_NOT_PREPARED_REASON = "Årsredovisning förbereds inte för den här företagsformen ännu."


def connected_filing_public_released() -> bool:
  """Whether direct filing to Bolagsverket is open to everyone (FORTKNOX_BOLAGSVERKET_FILING_ENABLED, CONNECTED_FILING_PUBLIC_RELEASED)."""
  return flag_enabled(settings.BOLAGSVERKET_FILING_ENABLED)


def _paper_reason(form_prepared: bool, enabled: bool, k3_form_supported: bool) -> str | None:
  if not form_prepared:
    return _FORM_NOT_PREPARED_REASON
  if enabled:
    return None
  if not k3_form_supported:
    return "Fortknox K3-dokument stöder ännu inte den här företagsformen."
  return "K3-dokumentet är ett granskningsutkast tills det har granskats av en redovisningskonsult och K3 har släppts i Fortknox."


def _ixbrl_reason(form_prepared: bool, form_has_taxonomy: bool, enabled: bool) -> str | None:
  if not form_prepared:
    return _FORM_NOT_PREPARED_REASON
  if enabled:
    return None
  if not form_has_taxonomy:
    return "iXBRL-generering stöds ännu endast för aktiebolag (taxonomin täcker inte den här företagsformen)."
  return "Fortknox skapar ännu inget iXBRL-dokument för K3-årsredovisningar."


def _filing_reason(release_gate_open: bool, form_prepared: bool, form_has_taxonomy: bool, ixbrl_enabled: bool, eligible: bool) -> str | None:
  if not release_gate_open:
    return "Direktinlämning öppnas först efter avtal, certifikat och godkänd acceptanstest."
  if not form_prepared:
    return _FORM_NOT_PREPARED_REASON
  if not form_has_taxonomy:
    return "Direktinlämning stöds ännu endast för aktiebolag."
  if not ixbrl_enabled:
    return "Direktinlämning av K3-årsredovisningar är ännu inte öppnad."
  return None if eligible else "Årsredovisningen uppfyller inte alla behörighets- och fullständighetskrav."


def get_annual_report_capabilities(
  entity_type: str, framework: AnnualReportFramework, eligibility: AnnualReportEligibilityResult | None = None
) -> AnnualReportCapabilities:
  """The form gate comes first: the document model is shaped for the forms whose profile prepares an årsredovisning, so a förening
  must not be offered an AB-shaped PDF or iXBRL just because its period closed. `entity_type` is the raw model value; an unknown
  form is treated as not prepared, never as an aktiebolag."""
  release_gate_open = connected_filing_public_released()
  form_prepared = is_entity_type(entity_type) and prepares_arsredovisning(entity_type)
  # A form the product prepares but no Bolagsverket taxonomy covers (an ekonomisk förening) files the PDF package on paper.
  form_has_taxonomy = form_prepared and is_entity_type(entity_type) and supports_ixbrl(entity_type)
  # K3 joins only behind its own default-off flag (ixbrl/k3_release.py), on top of the release gate below.
  ixbrl_enabled = form_has_taxonomy and (framework == "k2" or (framework == "k3" and k3_ixbrl_enabled()))
  eligible = eligibility is not None and eligibility["digital_filing_eligible"]
  # K3 goes on paper once its release flag is on, and only for the form its document is built for, the aktiebolag
  # (k3_release.py): a bostadsrättsförening's or ekonomisk förening's K3 document is not finished.
  paper_enabled = form_prepared and (framework == "k2" or k3_arsredovisning_released_for(entity_type))
  return {
    "paper": {
      "enabled": paper_enabled,
      "delivery": "post",
      "reason": _paper_reason(form_prepared, paper_enabled, form_prepared and k3_document_covers_form(entity_type)),
    },
    "ixbrl_preview": {"enabled": ixbrl_enabled, "reason": _ixbrl_reason(form_prepared, form_has_taxonomy, ixbrl_enabled)},
    "connected_filing": {
      "enabled": release_gate_open and ixbrl_enabled and eligible,
      "release_gate_open": release_gate_open,
      "reason": _filing_reason(release_gate_open, form_prepared, form_has_taxonomy, ixbrl_enabled, eligible),
    },
  }
