"""The circuit breaker of one bank sync cron run against Enable Banking being gone early (port of
src/extensions/general/enable-banking/lib/provider-circuit.ts, ported early by banking.api.01).

When the contract with Enable Banking ends, every call answers a credential-level 401/403 (is_credential_rejection): not
one consent, the application. A run that kept going would spend a provider call per connection and leave a few hundred
identical failures behind. This reads the first two connections a run tries: when both were refused at the credential
level the circuit trips, the run starts no further connection and nothing is written on any row.

Only the credential error counts. A dead consent (SessionExpiredError), a bank refusing (AspspUnavailableError), a
connector hop failing (ConnectorSyncError) and every other failure are about one connection and never trip it. Pure: the
cron feeds it outcomes.
"""

from typing import TypeGuard

from api.open_banking.api_client import ProviderCredentialError

CREDENTIAL_TRIP_ATTEMPTS = 2
"""How many of the first connections tried must be refused at the credential level before the run stops."""


def is_credential_rejection_error(error: object) -> TypeGuard[ProviderCredentialError]:
  """Whether a sync failure is Enable Banking (or the connector) refusing the application's credentials."""
  return isinstance(error, ProviderCredentialError)


class ProviderCircuit:
  """createProviderCircuit. `attempts`: connections finished so far, successes included. `credential_failures`: those
  that ended with a credential-level refusal, over the whole run."""

  def __init__(self) -> None:
    self._first_outcomes: list[bool] = []
    self.attempts = 0
    self.credential_failures = 0

  def record(self, error: BaseException | None) -> None:
    """Report one finished connection: the error it ended with, or None for a success."""
    self.attempts += 1
    refused = is_credential_rejection_error(error)
    if refused:
      self.credential_failures += 1
    if len(self._first_outcomes) < CREDENTIAL_TRIP_ATTEMPTS:
      self._first_outcomes.append(refused)

  @property
  def tripped(self) -> bool:
    """The first CREDENTIAL_TRIP_ATTEMPTS connections were all refused at the credential level: start nothing more."""
    return len(self._first_outcomes) == CREDENTIAL_TRIP_ATTEMPTS and all(self._first_outcomes)
