"""An SIE file's balances per object, #OIB and #OUB (issue #3313; port of src/lib/import/sie-object-balances.ts).

A balance sheet account's opening balance is split into one tagged line per object of an accumulating dimension and an
untagged remainder, so the account's total never changes."""

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from api.common.js_json import js_to_number
from api.dimensions.carry import ObjectBalanceSplit, carries_object_balances
from api.money import from_double, round_ore_double, to_double
from api.sie.effective_balances import is_balance_sheet_account
from api.sie.notices import ImportNotice, make_notice

_REFUSED = re.compile(r'["{}]')

type ObjectBalanceSkipReason = Literal["result_account", "vat_account", "resetting_dimension", "invalid_code", "second_dimension"]


def is_valid_registry_code(code: str) -> bool:
  """isValidRegistryCode: the dimension_values.code CHECK, 1-40 characters (UTF-16 units, as `.length`) and none of `"{}`."""
  return 1 <= len(code.encode("utf-16-le", "surrogatepass")) // 2 <= 40 and not _REFUSED.search(code)


@dataclass(frozen=True, slots=True)
class MultiDimensionAccount:
  account: str
  used_dim_no: str
  ignored_dim_nos: list[str]


@dataclass(slots=True)
class ObjectBalancePlan:
  by_account: dict[str, list[ObjectBalanceSplit]] = field(default_factory=dict)
  """By source account, the object parts to split off its balance."""
  applied: int = 0
  """Rows that became a split part."""
  skipped: dict[ObjectBalanceSkipReason, int] = field(
    default_factory=lambda: {"result_account": 0, "vat_account": 0, "resetting_dimension": 0, "invalid_code": 0, "second_dimension": 0}
  )
  multi_dimension_accounts: list[MultiDimensionAccount] = field(default_factory=list)
  """Accounts with rows on several accumulating dimensions. The file never gives the joint distribution, so one dimension
  (projekt when present) splits the balance and the others are left untagged."""


@dataclass(slots=True)
class _ObjectTotal:
  amount: float = 0.0
  rows: int = 0


def _skip_reason(row: Mapping[str, Any], accumulating: Collection[str]) -> ObjectBalanceSkipReason | None:
  if not is_balance_sheet_account(row["account"]):
    return "result_account"
  if not carries_object_balances(row["account"]):
    return "vat_account"
  if row["dimNo"] not in accumulating:
    return "resetting_dimension"
  return None if is_valid_registry_code(row["code"]) else "invalid_code"


def plan_object_balances(rows: Sequence[Mapping[str, Any]], accumulating: Collection[str]) -> ObjectBalancePlan:
  """planObjectBalances: which object rows split which account's balance. `rows` are one year's; duplicates of the same
  account, dimension and code are summed."""
  plan = ObjectBalancePlan()
  candidates: dict[str, dict[str, dict[str, _ObjectTotal]]] = {}
  for row in rows:
    reason = _skip_reason(row, accumulating)
    if reason is not None:
      plan.skipped[reason] += 1
      continue
    total = candidates.setdefault(row["account"], {}).setdefault(row["dimNo"], {}).setdefault(row["code"], _ObjectTotal())
    total.amount = round_ore_double(total.amount + to_double(row["amount"]))
    total.rows += 1

  for account, by_dim in candidates.items():
    dim_nos = sorted(by_dim, key=js_to_number)
    used = "6" if "6" in by_dim else dim_nos[0]
    ignored = [dim_no for dim_no in dim_nos if dim_no != used]
    if ignored:
      plan.multi_dimension_accounts.append(MultiDimensionAccount(account, used, ignored))
      plan.skipped["second_dimension"] += sum(total.rows for dim_no in ignored for total in by_dim[dim_no].values())
    plan.applied += sum(total.rows for total in by_dim[used].values())
    parts: list[ObjectBalanceSplit] = [
      {"dimensions": {used: code}, "amount": from_double(total.amount)} for code, total in by_dim[used].items() if total.amount != 0
    ]
    if parts:
      plan.by_account[account] = parts
  return plan


_SOURCE_LABELS: Final = {"oib": "#OIB", "prior_oub": "#OUB för föregående år", "oub": "#OUB"}


def describe_object_balance_plan(plan: ObjectBalancePlan, source: Literal["oib", "prior_oub", "oub"]) -> list[dict[str, str]]:
  """describeObjectBalancePlan: what the split will do, for the preview: one issue per outcome, {severity, message}."""
  rows = f"objektbalanser ({_SOURCE_LABELS[source]})"
  skipped = plan.skipped
  told = (
    (
      plan.applied,
      f"fördelar den ingående balansen per projekt på {len(plan.by_account)} konton: "
      + "varje objekt får en egen IB-rad och resten av kontots IB bokförs utan objekt",
    ),
    (skipped["result_account"], "på resultatkonton hoppas över: resultatkonton har ingen ingående balans"),
    (
      skipped["vat_account"],
      "på momskonton (26xx) hoppas över: momskontonas ingående balans fördelas inte per projekt utan bokförs utan objekt",
    ),
    (
      skipped["resetting_dimension"],
      "på dimensioner som nollställs vid årsskiftet (till exempel kostnadsställe) hoppas över: "
      + "bara dimensioner som ackumuleras över åren (projekt) förs vidare till IB",
    ),
    (skipped["invalid_code"], 'hoppas över: objektkoden är ogiltig (1-40 tecken, inte " { })'),
  )
  issues = [{"severity": "info", "message": f"{count} {rows} {outcome}"} for count, outcome in told if count > 0]
  for entry in plan.multi_dimension_accounts:
    dimensions = ", ".join([entry.used_dim_no, *entry.ignored_dim_nos])
    message = f"Konto {entry.account} har objektbalanser på flera dimensioner som förs vidare ({dimensions}): "
    issues.append({"severity": "warning", "message": f"{message}IB delas upp på dimension {entry.used_dim_no}, övriga bokförs utan objekt"})
  return issues


def opening_balance_split_refused_notice(refusal: Mapping[str, Any]) -> tuple[str, ImportNotice]:
  """openingBalanceSplitRefusedNotice: why the IB was booked per account and not per project, as the import result's warning
  and its notice. `refusal` is `{reason: 'registry', detail}` (the dimension registry refused an object) or `{reason:
  'line_limit', lines}` (the split is larger than one verifikat of a job may be)."""
  if refusal["reason"] == "registry":
    return (
      "Ingående balans bokfördes utan fördelning per projekt: dimensionsregistret godtog inte alla objekt i filens objektbalanser "
      + f"({refusal['detail']}). Kontonas saldon är oförändrade.",
      make_notice("sie_ib_project_split_refused", "notice", {"detail": refusal["detail"]}),
    )
  return (
    f"Ingående balans bokfördes utan fördelning per projekt: uppdelningen gav {refusal['lines']} rader och överskrider gränsen för en verifikation "
    + "(2 000 rader eller 1 MB). Kontonas saldon är oförändrade.",
    make_notice("sie_ib_project_split_too_large", "notice", {"lines": refusal["lines"]}),
  )
