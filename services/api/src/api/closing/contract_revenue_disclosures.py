"""The note facts of pågående arbeten, as the K3 disclosure matrix reads them (src/lib/bokslut/pagaende-arbeten/disclosures.ts):
- 23.29 a, every company: the principle (successiv vinstavräkning or the färdigställandemetod a juridisk person may use, 23.31);
- 23.29 b, every company: the methods used for the färdigställandegrad;
- 23.30, större företag: upparbetade intäkter, fakturerade belopp and belopp innehållna av beställaren on the balansdag;
- ÅRL 5 kap. 5 § andra stycket: the gross amounts netted per contract (upparbetad intäkt against fakturerat, 23.27 kommentar)."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import get_args

from api.closing.contract_revenue_calculator import ContractInput, ContractPosition, ContractRevenueResult, GradeMethod
from api.closing.contract_revenue_methods import ContractRevenueMethod
from api.money import round_ore


@dataclass(frozen=True, slots=True)
class InProgress:
  """23.30 a-c, summed over the contracts in progress on balansdagen."""

  upparbetade_intakter: Decimal
  fakturerade_belopp: Decimal
  innehallna_belopp: Decimal


@dataclass(frozen=True, slots=True)
class GrossAmounts:
  upparbetat: Decimal
  fakturerat: Decimal


@dataclass(frozen=True, slots=True)
class NettedGross:
  """ÅRL 5:5: the gross amounts behind the net assets and the net liabilities."""

  assets: GrossAmounts
  liabilities: GrossAmounts


@dataclass(frozen=True, slots=True)
class ContractRevenueDisclosures:
  # 23.29 a.
  principle: ContractRevenueMethod
  # 23.29 b: the methods in use, each once, in a fixed order.
  completion_methods: list[GradeMethod]
  in_progress: InProgress
  netted_gross: NettedGross
  # The expected losses provided for (23.24, 23.32).
  befarade_forluster: Decimal


def contract_revenue_disclosures(result: ContractRevenueResult, contracts: Sequence[ContractInput]) -> ContractRevenueDisclosures:
  """`contracts` are those the result was computed from."""
  by_id = {contract.id: contract for contract in contracts}
  in_progress = [(position, by_id[position.id]) for position in result.positions if not by_id[position.id].vasentligen_fullgjort]
  methods = {contract.fardigstallandegrad_metod for _, contract in in_progress if contract.kind == "fast_pris"}
  return ContractRevenueDisclosures(
    principle=result.method,
    completion_methods=[method for method in get_args(GradeMethod.__value__) if method in methods],
    in_progress=InProgress(
      upparbetade_intakter=_total(position.upparbetad_intakt for position, _ in in_progress),
      fakturerade_belopp=_total(contract.fakturerat for _, contract in in_progress),
      innehallna_belopp=_total(contract.innehallna_belopp for _, contract in in_progress),
    ),
    netted_gross=NettedGross(
      assets=_gross([held for held in in_progress if held[0].netto > 0]),
      liabilities=_gross([held for held in in_progress if held[0].netto < 0]),
    ),
    befarade_forluster=_total(position.befarad_forlust for position in result.positions),
  )


def _gross(held: Sequence[tuple[ContractPosition, ContractInput]]) -> GrossAmounts:
  return GrossAmounts(_total(position.upparbetad_intakt for position, _ in held), _total(contract.fakturerat for _, contract in held))


def _total(values: Iterable[Decimal]) -> Decimal:
  return round_ore(sum(values, Decimal(0)))
