"""The company account a payment file pays from (lib/payments/paying-account.ts, banking.api.17).

Typed stub, needed by salary.delta.02 (stubs/salary.csv).
"""

from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

_SOURCE = "src/lib/payments/paying-account.ts"


class PayingAccountSummary(TypedDict):
  """The paying account as a person recognises it, without its IBAN beyond the last four characters."""

  cash_account_id: str | None
  name: str | None
  ledger_account: str
  iban_last4: str | None


class PayingAccount(PayingAccountSummary):
  iban: str
  bic: str
  # Looked up (IBAN bank code, clearing number, bank name), not saved or named by the bank connection.
  bic_derived: bool


type PayingAccountMissing = Literal["iban", "bic"]


class PayingAccountResolution(TypedDict):
  """`{ok: True, account: PayingAccount}` or `{ok: False, missing, account: PayingAccountSummary}`."""

  ok: bool
  missing: NotRequired[PayingAccountMissing]
  account: Any


async def resolve_paying_account(
  session: AsyncSession, company_id: Any, log: Any, *, settings: Mapping[str, Any] | None, booked_ledger_account: str | None = None
) -> PayingAccountResolution:
  raise PortStub(f"{_SOURCE}:resolvePayingAccount")


def paying_account_missing_sv(missing: PayingAccountMissing, account: PayingAccountSummary) -> str:
  raise PortStub(f"{_SOURCE}:payingAccountMissingSv")


def paying_account_missing_en(missing: PayingAccountMissing, account: PayingAccountSummary) -> str:
  raise PortStub(f"{_SOURCE}:payingAccountMissingEn")


def derived_bic_warning_sv(account: PayingAccount) -> str:
  raise PortStub(f"{_SOURCE}:derivedBicWarningSv")


def paying_account_summary(account: PayingAccountSummary) -> PayingAccountSummary:
  raise PortStub(f"{_SOURCE}:payingAccountSummary")
