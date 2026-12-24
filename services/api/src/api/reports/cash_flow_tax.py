"""Income tax in the kassaflödesanalys (src/lib/reports/cash-flow-tax.ts). Value stub (RULINGS ruling 1): the refusal the K3
årsredovisning explains; the reports module ports the allocation."""


class CashFlowTaxAllocationError(Exception):
  """Income tax cannot be separated from other taxes in the year's postings."""

  code = "CASH_FLOW_TAX_ALLOCATION_REQUIRED"

  def __init__(self) -> None:
    super().__init__("Income tax cannot be separated from other taxes in these postings")
