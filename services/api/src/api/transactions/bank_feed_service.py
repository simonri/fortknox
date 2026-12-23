"""The bank feed service every door runs: consents, account selection and syncs through Open Payments
(src/lib/bank-feed/service.ts, banking.api.12).

Stubs (PLAN 4.10) for the routes of banking.api.10 (bank_feed_endpoints, bank_feed_invite_endpoints). Every function
answers an OperationOutcome (api.invoices.service). `input` carries the TS's own keys; a signer is
order_request_signer.signer_from_request's dict, with `lookupOnFile` False on the signatory link.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub
from api.invoices.service import OperationOutcome
from api.transactions.operation_context import OperationContext

_TS = "src/lib/bank-feed/service.ts"


async def list_bank_feed_banks(ctx: OperationContext) -> OperationOutcome:
  """listBankFeedBanks: `{banks: [{bic, name, logo_url, decoupled, redirect}]}`; OPEN_BANKING_NOT_AVAILABLE with
  details `{reason}` when the door is closed for the company."""
  raise PortStub(f"{_TS}:listBankFeedBanks")


async def get_bank_feed_bank_details(ctx: OperationContext, bic: str) -> OperationOutcome:
  """getBankFeedBankDetails: one bank by its upper-case BIC."""
  raise PortStub(f"{_TS}:getBankFeedBankDetails")


async def get_bank_feed_overview(ctx: OperationContext) -> OperationOutcome:
  """getBankFeedOverview: the company's Open Payments connections and whether it may make one."""
  raise PortStub(f"{_TS}:getBankFeedOverview")


async def get_bank_feed_connection(ctx: OperationContext, connection_id: str) -> OperationOutcome:
  """getBankFeedConnection: one connection as the dashboard shows it; NOT_FOUND for a row the company does not have
  (an id that is no uuid included: the session routes pass the path value through)."""
  raise PortStub(f"{_TS}:getBankFeedConnection")


async def start_bank_feed_consent(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """startBankFeedConsent: `{bic, affiliatedAspspId, accountContext, method, replaceConnectionId, returnTo,
  returnOrigin, returnToken?, signer}`."""
  raise PortStub(f"{_TS}:startBankFeedConsent")


async def poll_bank_feed_consent(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """pollBankFeedConsent: `{connectionId, signer}`."""
  raise PortStub(f"{_TS}:pollBankFeedConsent")


async def restart_bank_feed_consent(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """restartBankFeedConsent: `{connectionId, method, returnTo, returnOrigin, returnToken?, signer}`."""
  raise PortStub(f"{_TS}:restartBankFeedConsent")


async def select_bank_feed_accounts(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """selectBankFeedAccounts: `{connectionId, accounts: [{uid, enabled, ledgerAccount}], method, returnTo,
  returnOrigin, returnToken?, signer, keepAlive}`. `keepAlive(work)` takes a no-argument coroutine function and runs
  it after the response (the TS's `after()`), its failure swallowed: the request's session is closed by then, so the
  work opens its own."""
  raise PortStub(f"{_TS}:selectBankFeedAccounts")


async def sync_bank_feed_connection(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """syncBankFeedConnection: `{connectionId, signer}`."""
  raise PortStub(f"{_TS}:syncBankFeedConnection")


async def disconnect_bank_feed_connection(ctx: OperationContext, connection_id: str) -> OperationOutcome:
  """disconnectBankFeedConnection: remove the connection and end its consent at the bank."""
  raise PortStub(f"{_TS}:disconnectBankFeedConnection")
