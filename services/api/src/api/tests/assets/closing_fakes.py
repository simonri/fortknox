"""The TS bodies of the closing rules the asset routes and schemas run for real (assets.api.01), used while
api.closing.service still stubs them (fake_while_stubbed): Accounted's route tests mocked only the Supabase-bound
service and kept these pure exports real. Once closing.api.03/04 port them the probes stop raising and the tests run
the ports with no edit.

- asset-service.ts: inBasRange, defaultAccountsForCategory, assetDeleteBlockReason, landRowValid, planComponentPatch (its
  validation of an asset without stored components, which is all the PATCH route reads)
- k3-components.ts: validateComponents
- opening-depreciation.ts: validateOpeningDepreciation
- k2-account-guard.ts: findK2ExcludedAccount, k2ExcludedAccountMessages
- asset-api.ts: replacementPreviewView, valueAdjustmentPreviewView
"""

import math
from typing import Any

import pytest
from api.accounts.bas_reference import get_bas_reference
from api.closing import service as closing
from api.common.dates import today_iso_stockholm
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_json import js_number, to_js_value
from api.companies.entity_type import prepares_arsredovisning
from api.money import round_ore_double
from api.tests.tenancy.conftest import fake_while_stubbed


def in_bas_range(account: str, range_: tuple[str, str]) -> bool:
  return range_[0] <= account <= range_[1]


_OWN_DEVELOPMENT_ACCOUNTS = {"asset": "1010", "accumulated": "1019", "expense": "7810"}


def default_accounts_for_category(category: str, framework: str | None, *, internally_generated: bool = False) -> dict[str, str]:
  if category == "immaterial" and internally_generated and framework == "k3":
    return dict(_OWN_DEVELOPMENT_ACCOUNTS)
  return closing.DEFAULT_ACCOUNTS_BY_CATEGORY[category]


def asset_delete_block_reason(asset: dict[str, Any], has_posted_depreciation_rows: bool) -> str | None:
  if asset.get("disposed_at") or asset.get("disposal_journal_entry_id"):
    return "disposed"
  if has_posted_depreciation_rows:
    return "depreciation_posted"
  if any(component.get("derecognition_journal_entry_id") for component in asset.get("components") or []):
    return "depreciation_posted"
  if asset.get("value_adjustments"):
    return "depreciation_posted"
  return None


def land_row_valid(row: dict[str, Any]) -> bool:
  if row["category"] != "land":
    return True
  components = row.get("k3_components")
  return (
    float(row.get("salvage_value") or 0) == 0
    and float(row.get("opening_accumulated_depreciation") or 0) == 0
    and not row.get("depreciation_start_date")
    and not (isinstance(components, list) and len(components) > 0)
  )


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool)


def validate_components(asset: dict[str, Any]) -> dict[str, list[str]]:
  errors: list[str] = []
  components = asset.get("k3_components")
  if components is None:
    return {"errors": []}
  if not isinstance(components, list):
    errors.append("k3_components måste vara en lista av komponenter eller null.")
    return {"errors": errors}
  if len(components) == 0:
    errors.append("k3_components får inte vara en tom lista: sätt fältet till null om tillgången inte använder komponentuppdelning.")
    return {"errors": errors}

  seen_ids: set[str] = set()
  total_cost = 0.0
  for index, component in enumerate(components):
    name = component.get("name")
    label = (name.strip() if isinstance(name, str) else "") or f"komponent {index + 1}"
    component_id = component.get("component_id")
    if component_id:
      if component_id in seen_ids:
        errors.append(f"{label}: komponenten finns två gånger.")
      seen_ids.add(component_id)
    cost = component.get("cost")
    if not _is_number(cost) or not math.isfinite(cost):
      errors.append(f"{label}: anskaffningsvärdet måste vara ett tal.")
      continue
    if cost <= 0:
      errors.append(f"{label}: anskaffningsvärdet måste vara större än 0.")
    life = component.get("useful_life_months", math.nan)
    if life is not None and (not _is_number(life) or life != life or life != math.floor(life) or life <= 0):
      errors.append(f"{label}: nyttjandeperioden måste vara ett positivt heltal månader, eller tom för mark som inte skrivs av.")
    salvage = component.get("salvage_value") or 0
    if not math.isfinite(salvage) or salvage < 0:
      errors.append(f"{label}: restvärdet får inte vara negativt.")
    elif salvage > cost:
      errors.append(f"{label}: restvärdet ({js_number(salvage)} kr) får inte överstiga anskaffningsvärdet ({js_number(cost)} kr).")

    own_date, asset_date = component.get("acquisition_date"), asset.get("acquisition_date")
    acquired = own_date if own_date is not None else asset_date
    if own_date and not is_iso_date_shaped(own_date):
      errors.append(f"{label}: anskaffningsdatumet måste vara ett datum (åååå-mm-dd).")
    elif own_date and asset_date and own_date < asset_date:
      errors.append(f"{label}: komponenten kan inte vara anskaffad före tillgången.")
    start = component.get("depreciation_start_date")
    if start and not is_iso_date_shaped(start):
      errors.append(f"{label}: avskrivningsstarten måste vara ett datum (åååå-mm-dd).")
    elif start and acquired and start < acquired:
      errors.append(f"{label}: avskrivningen kan inte börja före anskaffningen.")

    opening = component.get("opening_accumulated_depreciation") or 0
    opening_date = component.get("opening_depreciation_date")
    if not math.isfinite(opening) or opening < 0:
      errors.append(f"{label}: redan avskrivet belopp får inte vara negativt.")
    elif opening > 0:
      if life is None:
        errors.append(f"{label}: en komponent som inte skrivs av kan inte ha redan avskrivet belopp.")
      elif opening > round_ore_double(cost - salvage):
        errors.append(f"{label}: redan avskrivet belopp får inte överstiga anskaffningsvärdet minus restvärdet.")
      if not opening_date:
        errors.append(f"{label}: ange datumet som redan avskrivet belopp avser.")
      elif acquired and opening_date < acquired:
        errors.append(f"{label}: datumet för redan avskrivet belopp får inte vara före anskaffningsdatumet.")
    total_cost = round_ore_double(total_cost + cost)

  expected = round_ore_double(float(asset["acquisition_cost"])) if _is_number(asset.get("acquisition_cost")) else math.nan
  if math.isfinite(expected) and abs(total_cost - expected) > 0.005:
    errors.append(
      f"Komponenterna summerar till {js_number(total_cost)} kr men tillgångens anskaffningsvärde är {js_number(expected)} kr. "
      + "Fördela hela anskaffningsvärdet på komponenterna."
    )
  return {"errors": errors}


def plan_component_patch(existing: dict[str, Any], body: dict[str, Any]) -> None:
  patch = to_js_value(body)
  components = patch.get("k3_components") or []
  if not components:
    return
  cost = patch.get("acquisition_cost", existing.get("acquisition_cost"))
  acquired = patch.get("acquisition_date", existing.get("acquisition_date"))
  errors = validate_components({"acquisition_cost": float(cost), "acquisition_date": acquired, "k3_components": components})["errors"]
  errors += [f"{c['name']}: komponenten finns inte bland tillgångens aktiva komponenter." for c in components if c.get("component_id")]
  if patch.get("salvage_value", 0) != 0:
    errors.append("Restvärdet anges per komponent för en tillgång med komponenter.")
  if errors:
    raise closing.AssetComponentsInvalidError(errors)


def validate_opening_depreciation(value: dict[str, Any], today: str | None = None) -> list[dict[str, str]]:
  today = today if today is not None else today_iso_stockholm()
  issues: list[dict[str, str]] = []
  amount = value.get("opening_accumulated_depreciation")
  amount = 0 if amount is None else amount
  date = value.get("opening_depreciation_date") or None

  if not math.isfinite(amount) or amount < 0:
    issues.append({"kind": "negative", "path": "opening_accumulated_depreciation", "message": "Redan avskrivet belopp får inte vara negativt."})
    return issues
  components = value.get("k3_components")
  if isinstance(components, list) and len(components) > 0:
    base = 0.0
    for component in components:
      if component.get("useful_life_months", 0) is not None:
        base = base + component["cost"] - (component.get("salvage_value") or 0)
    depreciable_base = round_ore_double(base)
  else:
    depreciable_base = round_ore_double(value["acquisition_cost"] - (value.get("salvage_value") or 0))
  if amount > depreciable_base:
    issues.append(
      {
        "kind": "exceeds_cost",
        "path": "opening_accumulated_depreciation",
        "message": "Redan avskrivet belopp får inte överstiga anskaffningsvärdet minus restvärdet.",
      }
    )
  if amount > 0 and not date:
    issues.append({"kind": "date_required", "path": "opening_depreciation_date", "message": "Ange datumet som redan avskrivet belopp avser."})
  if amount > 0 and date:
    if date > today:
      issues.append(
        {"kind": "date_future", "path": "opening_depreciation_date", "message": "Datumet för redan avskrivet belopp får inte vara senare än i dag."}
      )
    if date < value["acquisition_date"]:
      issues.append(
        {
          "kind": "date_before_acquisition",
          "path": "opening_depreciation_date",
          "message": "Datumet för redan avskrivet belopp får inte vara före anskaffningsdatumet.",
        }
      )
  return issues


def find_k2_excluded_account(account_numbers: list[str | None]) -> Any:
  for account_number in account_numbers:
    if not account_number:
      continue
    reference = get_bas_reference(account_number)
    if reference is not None and reference["k2_excluded"]:
      return reference
  return None


def _is_egenupparbetad_immateriell(account: Any) -> bool:
  return bool(account["k2_excluded"]) and account["account_class"] == 1 and account["account_group"] == "10"


def k2_excluded_account_messages(account: Any, entity_type: str | None = None) -> dict[str, str]:
  label = f"{account['account_number']} ({account['account_name']})"
  prepares = prepares_arsredovisning(entity_type) if entity_type else False  # type: ignore[arg-type]

  if _is_egenupparbetad_immateriell(account):
    if not prepares:
      return {
        "message_sv": f"Konto {label} är i BAS-kontoplanen reserverat för egenupparbetade "
        + "utvecklingsutgifter och markerat Ej K2: anläggningsregistret tar inte emot det. "
        + "En förvärvad immateriell tillgång bokförs på 1090 "
        + "(Övriga immateriella anläggningstillgångar).",
        "message_en": f"Account {label} is reserved in the BAS chart of accounts for internally generated "
        + "development expenditure and marked Ej K2: the asset register does not accept it. "
        + "An acquired intangible asset belongs on 1090 "
        + "(Övriga immateriella anläggningstillgångar).",
      }
    return {
      "message_sv": f"Konto {label} är reserverat för egenupparbetade utvecklingsutgifter, som bara får "
      + "aktiveras enligt K3 (BFNAR 2016:10 punkt 10.4). En förvärvad immateriell tillgång "
      + "bokförs på 1090 (Övriga immateriella anläggningstillgångar).",
      "message_en": f"Account {label} is reserved for internally generated development expenditure, which "
      + "may only be capitalized under K3 (BFNAR 2016:10 paragraph 10.4). An acquired "
      + "intangible asset belongs on 1090 (Övriga immateriella anläggningstillgångar).",
    }

  if not prepares:
    return {
      "message_sv": f"Konto {label} är markerat Ej K2 i BAS-kontoplanen: anläggningsregistret tar inte emot det. Välj ett annat konto för tillgången.",
      "message_en": f"Account {label} is marked Ej K2 in the BAS chart of accounts: the asset register "
      + "does not accept it. Choose a different account for the asset.",
    }

  return {
    "message_sv": f"Konto {label} är markerat Ej K2 i BAS-kontoplanen och förutsätter K3.",
    "message_en": f"Account {label} is marked Ej K2 in the BAS chart of accounts and presumes the K3 framework.",
  }


def _voucher_lines_view(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [
    {
      "account_number": line["account_number"],
      "debit": line["debit_amount"],
      "credit": line["credit_amount"],
      "description": line.get("line_description"),
    }
    for line in lines
  ]


def replacement_preview_view(preview: dict[str, Any]) -> dict[str, Any]:
  plan = preview["plan"]
  return {
    "asset_name": preview["asset"]["name"],
    "component_name": plan["component_name"],
    "fiscal_period_id": preview["fiscal_period"]["id"],
    "cost": plan["cost"],
    "depreciation_to_date": plan["depreciation_to_date"],
    "accumulated_depreciation_cleared": plan["accumulated_cleared"],
    "carrying_amount_loss": plan["carrying_amount"],
    "new_component": plan["new_component"],
    "lines": _voucher_lines_view(plan["lines"]),
  }


def value_adjustment_preview_view(preview: dict[str, Any]) -> dict[str, Any]:
  return {
    "asset_name": preview["asset"]["name"],
    "kind": preview["kind"],
    "fiscal_period_id": preview["fiscal_period"]["id"],
    "adjustment_date": preview["adjustment_date"],
    "recoverable_amount": preview["recoverable_amount"],
    "carrying_amount_before": preview["carrying_amount_before"],
    "amount": preview["amount"],
    "carrying_amount_after": preview["carrying_amount_after"],
    "components": preview.get("components"),
    "lines": _voucher_lines_view(preview["lines"]),
  }


_PROBE_REPLACEMENT = {
  "asset": {"name": ""},
  "fiscal_period": {"id": ""},
  "plan": {
    "lines": [],
    "component_name": "",
    "cost": 0,
    "depreciation_to_date": 0,
    "accumulated_cleared": 0,
    "carrying_amount": 0,
    "new_component": None,
  },
}
_PROBE_VALUE_ADJUSTMENT = {
  "asset": {"name": ""},
  "fiscal_period": {"id": ""},
  "kind": "impairment",
  "adjustment_date": "",
  "recoverable_amount": 0,
  "carrying_amount_before": 0,
  "amount": 0,
  "carrying_amount_after": 0,
  "lines": [],
}
_PROBE_ACCOUNT = {"account_number": "1010", "account_name": "", "account_class": 1, "account_group": "10", "k2_excluded": True}


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  """Every fake above, each only while closing's export still raises PortStub."""
  fake_while_stubbed(monkeypatch, closing, "in_bas_range", in_bas_range, "1000", ("1000", "1000"))
  fake_while_stubbed(monkeypatch, closing, "default_accounts_for_category", default_accounts_for_category, "machinery", None)
  fake_while_stubbed(monkeypatch, closing, "asset_delete_block_reason", asset_delete_block_reason, {}, False)
  fake_while_stubbed(monkeypatch, closing, "validate_components", validate_components, {"acquisition_cost": 1, "k3_components": None})
  fake_while_stubbed(monkeypatch, closing, "land_row_valid", land_row_valid, {"category": "machinery"})
  fake_while_stubbed(monkeypatch, closing, "plan_component_patch", plan_component_patch, {"acquisition_cost": 1, "acquisition_date": "2025-01-01"}, {})
  fake_while_stubbed(
    monkeypatch, closing, "validate_opening_depreciation", validate_opening_depreciation, {"acquisition_cost": 1, "acquisition_date": "2025-01-01"}
  )
  fake_while_stubbed(monkeypatch, closing, "find_k2_excluded_account", find_k2_excluded_account, [])
  fake_while_stubbed(monkeypatch, closing, "k2_excluded_account_messages", k2_excluded_account_messages, _PROBE_ACCOUNT, None)
  fake_while_stubbed(monkeypatch, closing, "replacement_preview_view", replacement_preview_view, _PROBE_REPLACEMENT)
  fake_while_stubbed(monkeypatch, closing, "value_adjustment_preview_view", value_adjustment_preview_view, _PROBE_VALUE_ADJUSTMENT)
