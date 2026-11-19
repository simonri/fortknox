"""The TS bodies of the closing rules the asset routes and schemas run for real (assets.api.01), used while
api.closing.service still stubs them (fake_while_stubbed): Accounted's route tests mocked only the Supabase-bound
service and kept these pure exports real. Once closing.api.03/04 port them the probes stop raising and the tests run
the ports with no edit.

- asset-service.ts: inBasRange, defaultAccountsForCategory, assetDeleteBlockReason
- k3-components.ts: validateComponents
- opening-depreciation.ts: validateOpeningDepreciation
- k2-account-guard.ts: findK2ExcludedAccount, k2ExcludedAccountMessages
"""

import math
from typing import Any

import pytest
from api.accounts.bas_reference import get_bas_reference
from api.closing import service as closing
from api.common.dates import today_iso_stockholm
from api.common.js_json import js_number
from api.companies.entity_type import prepares_arsredovisning
from api.money import js_math_round
from api.tests.tenancy.conftest import fake_while_stubbed


def in_bas_range(account: str, range_: tuple[str, str]) -> bool:
  return range_[0] <= account <= range_[1]


_ACQUIRED_IMMATERIAL_ACCOUNTS = {"asset": "1090", "accumulated": "1099"}


def default_accounts_for_category(category: str, framework: str | None) -> dict[str, str]:
  defaults = closing.DEFAULT_ACCOUNTS_BY_CATEGORY[category]
  if category != "immaterial" or framework == "k3":
    return defaults
  return {**defaults, **_ACQUIRED_IMMATERIAL_ACCOUNTS}


def asset_delete_block_reason(asset: dict[str, Any], has_posted_depreciation_rows: bool) -> str | None:
  if asset.get("disposed_at") or asset.get("disposal_journal_entry_id"):
    return "disposed"
  if has_posted_depreciation_rows:
    return "depreciation_posted"
  return None


_COMPONENT_SUM_TOLERANCE_KR = 1


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool)


def _round2(x: float) -> str:
  return js_number(js_math_round(x * 100) / 100)


def validate_components(asset: dict[str, Any]) -> dict[str, list[str]]:
  errors: list[str] = []
  components = asset.get("k3_components")
  if components is None:
    return {"errors": []}
  if not isinstance(components, list):
    errors.append("k3_components måste vara en lista av komponenter eller null.")
    return {"errors": errors}
  if len(components) == 0:
    errors.append("k3_components får inte vara en tom lista: sätt fältet till null om asset inte använder komponentuppdelning.")
    return {"errors": errors}

  total_cost = 0.0
  for index, component in enumerate(components):
    name = component.get("name")
    label = (name.strip() if isinstance(name, str) else "") or f"komponent {index + 1}"
    cost = component.get("cost")
    if not _is_number(cost) or not math.isfinite(cost):
      errors.append(f"{label}: anskaffningsvärdet måste vara ett tal.")
      continue
    if cost <= 0:
      errors.append(f"{label}: anskaffningsvärdet måste vara större än 0.")
    life = component.get("useful_life_months")
    if not _is_number(life) or life != math.floor(life) or life <= 0:
      errors.append(f"{label}: nyttjandeperioden måste vara ett positivt heltal månader.")
    salvage = component.get("salvage_value")
    if salvage is not None:
      if not _is_number(salvage) or not math.isfinite(salvage) or salvage < 0:
        errors.append(f"{label}: restvärdet får inte vara negativt.")
      elif salvage > cost:
        errors.append(f"{label}: restvärdet ({js_number(salvage)} kr) får inte överstiga anskaffningsvärdet ({js_number(cost)} kr).")
    total_cost += cost

  expected = float(asset["acquisition_cost"]) if _is_number(asset.get("acquisition_cost")) else math.nan
  if math.isfinite(expected) and abs(total_cost - expected) > _COMPONENT_SUM_TOLERANCE_KR:
    errors.append(
      f"Komponenter summerar till {_round2(total_cost)} kr men asset.acquisition_cost är {_round2(expected)} kr: "
      + f"differensen får vara högst {_COMPONENT_SUM_TOLERANCE_KR} kr."
    )
  return {"errors": errors}


def validate_opening_depreciation(value: dict[str, Any], today: str | None = None) -> list[dict[str, str]]:
  today = today if today is not None else today_iso_stockholm()
  issues: list[dict[str, str]] = []
  amount = value.get("opening_accumulated_depreciation")
  amount = 0 if amount is None else amount
  date = value.get("opening_depreciation_date") or None

  if not math.isfinite(amount) or amount < 0:
    issues.append({"kind": "negative", "path": "opening_accumulated_depreciation", "message": "Redan avskrivet belopp får inte vara negativt."})
    return issues
  salvage = value.get("salvage_value")
  depreciable_base = js_math_round((value["acquisition_cost"] - float(salvage if salvage is not None else 0)) * 100) / 100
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
  components = value.get("k3_components")
  if amount > 0 and isinstance(components, list) and len(components) > 0:
    issues.append(
      {
        "kind": "components",
        "path": "opening_accumulated_depreciation",
        "message": "Redan avskrivet belopp för tillgångar med K3-komponenter stöds inte ännu. Behåll komponentuppdelningen.",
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


_PROBE_ACCOUNT = {"account_number": "1010", "account_name": "", "account_class": 1, "account_group": "10", "k2_excluded": True}


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  """Every fake above, each only while closing's export still raises PortStub."""
  fake_while_stubbed(monkeypatch, closing, "in_bas_range", in_bas_range, "1000", ("1000", "1000"))
  fake_while_stubbed(monkeypatch, closing, "default_accounts_for_category", default_accounts_for_category, "machinery", None)
  fake_while_stubbed(monkeypatch, closing, "asset_delete_block_reason", asset_delete_block_reason, {}, False)
  fake_while_stubbed(monkeypatch, closing, "validate_components", validate_components, {"acquisition_cost": 1, "k3_components": None})
  fake_while_stubbed(
    monkeypatch, closing, "validate_opening_depreciation", validate_opening_depreciation, {"acquisition_cost": 1, "acquisition_date": "2025-01-01"}
  )
  fake_while_stubbed(monkeypatch, closing, "find_k2_excluded_account", find_k2_excluded_account, [])
  fake_while_stubbed(monkeypatch, closing, "k2_excluded_account_messages", k2_excluded_account_messages, _PROBE_ACCOUNT, None)
