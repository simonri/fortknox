"""The one Swedish name of each method for pågående arbeten, as K3 kapitel 23 names it
(src/lib/bokslut/pagaende-arbeten/methods.ts): successiv vinstavräkning (23.17-23.27) and, for a juridisk person,
färdigställandemetoden (23.31-23.37). Huvudregeln and alternativregeln are K2's names (BFNAR 2016:10 punkt 6.15-6.25) and never
name a K3 method. The verifikat text and the årsredovisning note read these."""

from typing import Literal

type ContractRevenueMethod = Literal["successiv", "fardigstallande"]

CONTRACT_REVENUE_METHOD_NAMES: dict[ContractRevenueMethod, str] = {
  "successiv": "Successiv vinstavräkning",
  "fardigstallande": "Färdigställandemetoden",
}


def contract_revenue_method_in_text(method: ContractRevenueMethod) -> str:
  """The name inside a sentence ("enligt successiv vinstavräkning")."""
  return CONTRACT_REVENUE_METHOD_NAMES[method].lower()
