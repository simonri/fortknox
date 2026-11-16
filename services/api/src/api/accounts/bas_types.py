"""The BAS reference account shape (src/lib/bookkeeping/bas-reference.ts BASReferenceAccount), apart from the data so
the generated class modules and their readers share it without an import cycle."""

from typing import Literal, TypedDict

type BASAccountType = Literal["asset", "liability", "equity", "revenue", "expense", "untaxed_reserves"]
type NormalBalance = Literal["debit", "credit"]


class BASReferenceAccount(TypedDict):
  account_number: str
  account_name: str
  account_class: int
  account_group: str
  account_type: BASAccountType
  normal_balance: NormalBalance
  description: str
  sru_code: str | None
  k2_excluded: bool
