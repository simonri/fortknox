"""Port of src/extensions/general/enable-banking/lib/__tests__/provider-circuit.test.ts (7): the circuit breaker of one
bank sync run, and the credential refusal it reads. The replaced fetch is test_enable_banking_api_client.py's `t`."""

import pytest
from api.open_banking.api_client import (
  AspspUnavailableError,
  ConnectorSyncError,
  ProviderCredentialError,
  SessionExpiredError,
  get_all_transactions_with_raw,
  is_credential_rejection,
)
from api.open_banking.provider_circuit import CREDENTIAL_TRIP_ATTEMPTS, ProviderCircuit, is_credential_rejection_error
from api.tests.banking.test_enable_banking_api_client import Transport, errors, raised, resp, t, warnings
from structlog.testing import capture_logs

__all__ = ["t"]


def refused() -> ProviderCredentialError:
  return ProviderCredentialError(401, '{"error":"Unauthorized"}')


def consent_dead() -> SessionExpiredError:
  return SessionExpiredError(401, '{"error":"CLOSED_SESSION"}')


@pytest.mark.parametrize(
  ("status", "body", "expected"),
  [
    (401, '{"error":"Unauthorized"}', True),
    (403, '{"message":"Forbidden"}', True),
    (401, "", True),
    # A dead consent is its own thing (SessionExpiredError), never a credential problem.
    (401, '{"error":"CLOSED_SESSION"}', False),
    (403, '{"message":"Session is closed"}', False),
    # Other statuses say nothing about credentials.
    (400, '{"error":"ASPSP_ERROR"}', False),
    (429, '{"error":"Unauthorized"}', False),
    (500, "Unauthorized", False),
  ],
)
def test_a_credential_rejection_is_a_401_or_403_that_names_no_session(status: int, body: str, expected: bool) -> None:
  assert is_credential_rejection(status, body) is expected


@pytest.mark.asyncio
class TestTheApplicationRefused:
  async def test_raises_provider_credential_error_on_a_bare_401_with_one_warn_line_and_no_error_line(self, t: Transport) -> None:
    t.impl = lambda: resp(401, '{"error":"Unauthorized"}')
    with capture_logs() as logs:
      error = await raised(get_all_transactions_with_raw("acc-1", "2026-10-01", "2026-11-10"))
    assert isinstance(error, ProviderCredentialError)
    assert error.status == 401
    assert any("application credentials refused" in entry["event"] for entry in warnings(logs))
    assert errors(logs) == []

  async def test_still_raises_session_expired_error_when_the_refusal_names_the_session(self, t: Transport) -> None:
    t.impl = lambda: resp(403, '{"error":"SESSION_EXPIRED"}')
    assert isinstance(await raised(get_all_transactions_with_raw("acc-1", "2026-10-01", "2026-11-10")), SessionExpiredError)


class TestTheProviderCircuit:
  def test_trips_when_the_first_two_connections_tried_were_both_refused_at_the_credential_level(self) -> None:
    circuit = ProviderCircuit()
    assert CREDENTIAL_TRIP_ATTEMPTS == 2
    circuit.record(refused())
    assert circuit.tripped is False
    circuit.record(refused())
    assert circuit.tripped is True
    assert (circuit.attempts, circuit.credential_failures) == (2, 2)
    # Whatever was in flight finishes and is counted; the trip holds.
    circuit.record(refused())
    circuit.record(None)
    assert circuit.tripped is True
    assert (circuit.attempts, circuit.credential_failures) == (4, 3)

  def test_does_not_trip_on_a_dead_consent_a_bank_refusing_a_connector_hop_failing_a_plain_error_or_a_success(self) -> None:
    for first in (
      consent_dead(),
      AspspUnavailableError(400, "{}", "ladder-exhausted", None),
      ConnectorSyncError(502, "HTTP_502", ""),
      RuntimeError("ASPSP 500"),
      None,
    ):
      circuit = ProviderCircuit()
      circuit.record(first)
      circuit.record(refused())
      assert (circuit.tripped, circuit.credential_failures) == (False, 1)
    # Two consent expiries in a row: two people to re-authorise, not the provider gone.
    consents = ProviderCircuit()
    consents.record(consent_dead())
    consents.record(consent_dead())
    assert (consents.tripped, consents.credential_failures) == (False, 0)

  def test_reads_only_the_first_two_connections(self) -> None:
    circuit = ProviderCircuit()
    for outcome in (None, refused(), refused(), refused()):
      circuit.record(outcome)
    assert (circuit.tripped, circuit.credential_failures) == (False, 3)

  def test_recognises_the_typed_error_alone(self) -> None:
    assert is_credential_rejection_error(refused())
    assert not is_credential_rejection_error(consent_dead())
    assert not is_credential_rejection_error(RuntimeError("Failed to get transactions (401): Unauthorized"))
    assert not is_credential_rejection_error(None)
