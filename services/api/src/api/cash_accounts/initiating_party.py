"""The bank-assigned ids a pain.001 file names its parties by (lib/payments/initiating-party.ts, banking.api.14).

Typed stub, needed by salary.delta.02 (stubs/salary.csv).
"""

from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from api.common.port_stub import PortStub


class BankFileIds(TypedDict):
  # {signerId, corporatePayId}: a Swedbank debtor only.
  swedbank: Mapping[str, str] | None
  nordeaSignerId: str | None
  nordeaAgreementId: str | None


class BankFileIdsResolution(TypedDict):
  """`{ok: True, ids}` or `{ok: False, missing, fields}`: the ids, or what the debtor's bank requires that settings lack."""

  ok: bool
  ids: NotRequired[BankFileIds]
  missing: NotRequired[Literal["swedbank_ids", "nordea_signer_id", "nordea_agreement_id"]]
  fields: NotRequired[list[str]]


def resolve_bank_file_ids(bic: str | None, settings: Mapping[str, Any] | None) -> BankFileIdsResolution:
  raise PortStub("src/lib/payments/initiating-party.ts:resolveBankFileIds")
