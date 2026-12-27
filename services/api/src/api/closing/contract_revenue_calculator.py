"""Pågående arbeten on balansdagen under K3 kapitel 23 (src/lib/bokslut/pagaende-arbeten/calculator.ts): successiv vinstavräkning
(23.17-23.27) and, for a juridisk person in a branch that IL 17 kap. 23 § names, the färdigställandemetod (23.31-23.32). Pure: the
contracts and the register's balances come in, the positions and the adjustment's journal lines come out.

Successiv vinstavräkning, per contract:
  - Uppdrag på löpande räkning (23.17): the income is the work performed and material delivered at the contract's rates, stated by
    the company.
  - Uppdrag till fast pris with a reliably estimable outcome (23.18): upparbetad intäkt = uppdragsinkomst x färdigställandegrad,
    the grade by the method that measures the work most reliably (23.22): incurred costs over estimated total costs, or a stated
    survey or physical grade.
  - Not reliably estimable (23.23): income only up to the incurred costs that the customer will probably reimburse.
  - Expected loss (23.24): the whole expected loss is a cost now; the provision is what the recognised result does not yet show.
  - Upparbetad intäkt less fakturerat is one net position per contract (23.27): an asset (1620) or a liability (2450). Positions
    of different contracts are not netted against each other.

Färdigställandemetoden (juridisk person): income when the work is väsentligen fullgjort; until then the incurred costs are an asset
and the invoiced amounts a liability (23.31), the expected loss a cost at once (23.32). The method applies to every such contract or
none (23.31 andra stycket), so it is a company choice, not a contract one.

The adjustment is the difference between the positions and what the register's own verifikat already hold on the position accounts,
so the same year can be recomputed and only the change is booked, and a balance the register did not book (another provision on
2290, a manual posting on 1620) is never moved. Every invoice in the year went to revenue as usual (with its VAT); the adjustment
moves revenue to or from the balance sheet on `revenue_adjustment`, which must be a class 3 account outside the momsdeklaration
rutor: upparbetad intäkt is not a supply for VAT, and an adjustment on 3001 would change ruta 05."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.closing.asset_disposal import voucher_line
from api.closing.contract_revenue_methods import ContractRevenueMethod
from api.money import Number, round_ore, to_double

type ContractRevenueIssueCode = Literal["CONTRACT_GRADE_MISSING", "CONTRACT_ESTIMATE_BELOW_INCURRED", "CONTRACT_LOPANDE_VALUE_MISSING"]
type GradeMethod = Literal["utgifter", "undersokning", "fysisk"]

_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class ContractInput:
  id: str
  name: str
  kind: Literal["fast_pris", "lopande_rakning"]
  # Uppdragsinkomst (23.19): the agreed price plus probable changes, claims and incentives.
  uppdragsinkomst: Decimal
  # Estimated total uppdragsutgifter (23.20).
  beraknade_totala_utgifter: Decimal
  # Uppdragsutgifter incurred to date, cumulative over the contract.
  nedlagda_utgifter: Decimal
  # Invoiced to date, cumulative over the contract, excluding VAT.
  fakturerat: Decimal
  # Of the invoiced amounts, held back by the customer until conditions are met (23.30 c).
  innehallna_belopp: Decimal
  # 23.18 a-d all hold. Ignored for löpande räkning.
  tillforlitligt_utfall: bool
  # How the grade is measured (23.22).
  fardigstallandegrad_metod: GradeMethod
  # The surveyed or physical grade, 0 to 1, when the method is not "utgifter".
  angiven_fardigstallandegrad: Decimal | None
  # 23.23: incurred costs the customer will probably reimburse; defaults to nedlagda_utgifter.
  ersattningsbara_utgifter: Decimal | None
  # Löpande räkning (23.17): the value of work performed and material delivered to date.
  upparbetat_lopande: Decimal | None
  # Färdigställandemetoden: the work is väsentligen fullgjort (23.31 kommentar).
  vasentligen_fullgjort: bool


@dataclass(frozen=True, slots=True)
class ContractPosition:
  id: str
  name: str
  # Färdigställandegrad in percent (fast pris under successiv vinstavräkning), else None.
  fardigstallandegrad_procent: Decimal | None = None
  # Income recognised to date, cumulative.
  upparbetad_intakt: Decimal = _ZERO
  # Upparbetad intäkt less fakturerat: positive an asset, negative a liability.
  netto: Decimal = _ZERO
  # Provision for the expected loss not yet in the recognised result.
  befarad_forlust: Decimal = _ZERO
  # Färdigställandemetoden: capitalised costs and invoiced amounts of an unfinished contract.
  balanserade_utgifter: Decimal = _ZERO
  fakturerat_skuld: Decimal = _ZERO


@dataclass(frozen=True, slots=True)
class ContractRevenueAccounts:
  # Class 3 account outside every momsdeklaration ruta.
  revenue_adjustment: str
  # Upparbetad men ej fakturerad intäkt.
  accrued_revenue: str = "1620"
  # Fakturerad men ej upparbetad intäkt.
  billed_in_advance: str = "2450"
  # Förluster i pågående arbeten.
  loss_expense: str = "6330"
  # Övriga avsättningar.
  loss_provision: str = "2290"
  # Pågående arbeten, nedlagda kostnader (färdigställandemetoden).
  wip_costs: str = "1471"
  # Förändring av pågående arbeten, nedlagda kostnader.
  wip_costs_change: str = "4970"
  # Pågående arbeten, fakturering (färdigställandemetoden).
  wip_billing: str = "2431"

  @property
  def positions(self) -> tuple[str, ...]:
    """The position accounts: those the adjustment takes to a target balance."""
    return (self.accrued_revenue, self.billed_in_advance, self.loss_provision, self.wip_costs, self.wip_billing)


@dataclass(frozen=True, slots=True)
class ContractRevenueIssue:
  code: ContractRevenueIssueCode
  contract_id: str


@dataclass(frozen=True, slots=True)
class ContractRevenueResult:
  method: ContractRevenueMethod
  positions: list[ContractPosition]
  # Target balances (debit positive) of the position accounts after the adjustment.
  targets: dict[str, Decimal]
  # The adjustment's journal lines, balanced; empty when the ledger already holds the positions.
  lines: list[dict[str, Any]]
  issues: list[ContractRevenueIssue]


def _ore(value: Number) -> Decimal:
  return round_ore(value) or _ZERO


def _stage_of_completion(contract: ContractInput, issues: list[ContractRevenueIssue]) -> float | None:
  if contract.fardigstallandegrad_metod != "utgifter":
    if contract.angiven_fardigstallandegrad is None:
      issues.append(ContractRevenueIssue("CONTRACT_GRADE_MISSING", contract.id))
      return None
    return _clamp01(to_double(contract.angiven_fardigstallandegrad))
  if contract.beraknade_totala_utgifter <= 0:
    issues.append(ContractRevenueIssue("CONTRACT_GRADE_MISSING", contract.id))
    return None
  if contract.nedlagda_utgifter > contract.beraknade_totala_utgifter:
    # The estimate must cover what is already spent (23.21: revise each balansdag).
    issues.append(ContractRevenueIssue("CONTRACT_ESTIMATE_BELOW_INCURRED", contract.id))
  return _clamp01(to_double(contract.nedlagda_utgifter) / to_double(contract.beraknade_totala_utgifter))


def _clamp01(value: float) -> float:
  return min(1.0, max(0.0, value))


def _expected_result(contract: ContractInput) -> Decimal:
  return contract.uppdragsinkomst - max(contract.beraknade_totala_utgifter, contract.nedlagda_utgifter)


def successiv_position(contract: ContractInput, issues: list[ContractRevenueIssue] | None = None) -> ContractPosition:
  """Successiv vinstavräkning for one contract (23.17-23.27); what is missing for it is added to `issues`."""
  found = [] if issues is None else issues
  grade: float | None = None
  if contract.kind == "lopande_rakning":
    if contract.upparbetat_lopande is None:
      found.append(ContractRevenueIssue("CONTRACT_LOPANDE_VALUE_MISSING", contract.id))
    upparbetad = _ore(contract.fakturerat if contract.upparbetat_lopande is None else contract.upparbetat_lopande)
  else:
    grade = _stage_of_completion(contract, found)
    if contract.tillforlitligt_utfall and grade is not None:
      upparbetad = _ore(to_double(contract.uppdragsinkomst) * grade)
    else:
      reimbursable = contract.ersattningsbara_utgifter
      upparbetad = _ore(contract.nedlagda_utgifter if reimbursable is None else min(contract.nedlagda_utgifter, reimbursable))
  # 23.24: the expected final result; whatever loss the recognised result (upparbetad less incurred) does not show yet is provided
  # for now.
  expected = _expected_result(contract)
  provision = _ZERO
  if contract.kind == "fast_pris" and expected < 0:
    provision = _ore(max(_ZERO, upparbetad - contract.nedlagda_utgifter - expected))
  return ContractPosition(
    id=contract.id,
    name=contract.name,
    fardigstallandegrad_procent=None if grade is None else _ore(grade * 100),
    upparbetad_intakt=upparbetad,
    netto=_ore(upparbetad - contract.fakturerat),
    befarad_forlust=provision,
  )


def fardigstallande_position(contract: ContractInput) -> ContractPosition:
  """Färdigställandemetoden for one contract (23.31-23.32)."""
  if contract.vasentligen_fullgjort:
    # Resultatavräknat: the whole income and cost are in the result.
    return ContractPosition(contract.id, contract.name, upparbetad_intakt=_ore(contract.fakturerat))
  # Unfinished: costs are an asset, invoices a liability, and an expected loss is a cost now (23.32) for the part the capitalised
  # costs do not already carry (the whole loss, as nothing is in the result yet).
  return ContractPosition(
    contract.id,
    contract.name,
    befarad_forlust=_ore(max(_ZERO, -_expected_result(contract))),
    balanserade_utgifter=_ore(contract.nedlagda_utgifter),
    fakturerat_skuld=_ore(contract.fakturerat),
  )


def compute_contract_revenue(
  method: ContractRevenueMethod, contracts: Sequence[ContractInput], accounts: ContractRevenueAccounts, balances: Mapping[str, Decimal]
) -> ContractRevenueResult:
  """The positions on balansdagen and the journal lines that move the ledger there from `balances`: what the register's own
  verifikat hold on the position accounts before the adjustment, debit positive."""
  issues: list[ContractRevenueIssue] = []
  positions = [successiv_position(contract, issues) if method == "successiv" else fardigstallande_position(contract) for contract in contracts]

  # Target balances, debit positive. Each contract's net position stands on its own side (23.27); provisions are a liability.
  targets = {
    accounts.accrued_revenue: _ore(sum((max(_ZERO, p.netto) for p in positions), _ZERO)),
    accounts.billed_in_advance: _ore(sum((min(_ZERO, p.netto) for p in positions), _ZERO)),
    accounts.loss_provision: _ore(-sum((p.befarad_forlust for p in positions), _ZERO)),
    accounts.wip_costs: _ore(sum((p.balanserade_utgifter for p in positions), _ZERO)),
    accounts.wip_billing: _ore(-sum((p.fakturerat_skuld for p in positions), _ZERO)),
  }
  change = {account: _ore(target - balances.get(account, _ZERO)) for account, target in targets.items()}

  # Revenue side: the change in net positions and in invoiced amounts held as a liability moves revenue (credit when the asset
  # grows or the billing liability shrinks). Cost side: the provision and the capitalised costs.
  revenue_change = change[accounts.accrued_revenue] + change[accounts.billed_in_advance] + change[accounts.wip_billing]
  moves = (
    (accounts.accrued_revenue, "Upparbetad men ej fakturerad intäkt", change[accounts.accrued_revenue]),
    (accounts.billed_in_advance, "Fakturerad men ej upparbetad intäkt", change[accounts.billed_in_advance]),
    (accounts.wip_billing, "Pågående arbeten, fakturering", change[accounts.wip_billing]),
    (accounts.revenue_adjustment, "Förändring av upparbetade intäkter", _ore(-revenue_change)),
    (accounts.loss_provision, "Befarade förluster i pågående arbeten", change[accounts.loss_provision]),
    (accounts.loss_expense, "Befarade förluster i pågående arbeten", -change[accounts.loss_provision]),
    (accounts.wip_costs, "Pågående arbeten, nedlagda kostnader", change[accounts.wip_costs]),
    (accounts.wip_costs_change, "Förändring av pågående arbeten", -change[accounts.wip_costs]),
  )
  lines = [voucher_line(account, description, debit=max(_ZERO, amount), credit=max(_ZERO, -amount)) for account, description, amount in moves if amount != 0]
  return ContractRevenueResult(method, positions, targets, lines, issues)
