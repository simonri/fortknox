"""The KPIs of the KPI page and the company's saved layout of them (port of src/lib/reports/kpi-definitions.ts)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.reports.service import VAT_INPUT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS


@dataclass(frozen=True, slots=True)
class KPIDefinition:
  id: str
  """Translation key suffix: `kpi.def_<id>_label` / `_description` / `_formula` / `_accounts`."""
  default_accounts: tuple[str, ...]
  customizable_accounts: bool
  default_visible: bool
  format: Literal["currency", "percentage", "days"]
  color_logic: Literal["positive-good", "negative-good", "neutral"]
  follows_dimension_filter: bool
  """A figure computed from the P&L (classes 3-8), which a dimension filter narrows. The others (cash, VAT, receivables,
  payment days) stay company-wide under a filter, so the KPI page hides them while one is active."""


KPI_DEFINITIONS: tuple[KPIDefinition, ...] = (
  KPIDefinition("netResult", (), False, True, "currency", "positive-good", True),
  KPIDefinition("cashPosition", ("1910", "1920", "1930", "1940", "1950", "1960", "1970", "1980"), True, True, "currency", "positive-good", False),
  KPIDefinition("outstandingReceivables", (resolve_account_role(PINNED_JURISDICTION, "accounts_receivable"),), False, True, "currency", "neutral", False),
  # The momsdeklaration's 26xx accounts, not 2650/1650: the moms no momsredovisning has moved yet.
  KPIDefinition("vatLiability", (*VAT_OUTPUT_ACCOUNTS, *VAT_INPUT_ACCOUNTS), True, True, "currency", "negative-good", False),
  KPIDefinition("grossMargin", (), False, False, "percentage", "positive-good", True),
  KPIDefinition("expenseRatio", (), False, False, "percentage", "negative-good", True),
  KPIDefinition("avgPaymentDays", (), False, False, "days", "negative-good", False),
)

ALL_KPI_IDS: tuple[str, ...] = tuple(d.id for d in KPI_DEFINITIONS)


def dimension_scoped_preferences(prefs: Mapping[str, Any]) -> dict[str, Any]:
  """dimensionScopedPreferences: the layout rendered while a dimension filter is active: the user's own minus the
  company-wide figures. Render-only, never saved."""
  scoped = {d.id for d in KPI_DEFINITIONS if d.follows_dimension_filter}
  return {**prefs, "visibleKpis": [kpi for kpi in prefs["visibleKpis"] if kpi in scoped]}


def get_default_preferences() -> dict[str, Any]:
  return {
    "visibleKpis": [d.id for d in KPI_DEFINITIONS if d.default_visible],
    "kpiOrder": list(ALL_KPI_IDS),
    "accountOverrides": {},
    "showMonthlyTable": True,
  }


def merge_with_defaults(prefs: Mapping[str, Any]) -> dict[str, Any]:
  """mergeWithDefaults: a KPIPreferences ({visibleKpis, kpiOrder, accountOverrides, showMonthlyTable}) with the default
  for every key the stored one lacks."""
  return {key: default if prefs.get(key) is None else prefs[key] for key, default in get_default_preferences().items()}
