"""Port of src/app/api/reconciliation/bank/run/__tests__/route.test.ts (12 cases): POST /reconciliation/bank/run. The TS
mocked runReconciliation and runUnattendedReconciliationSweep and queued the cash_accounts read; here the two services
are replaced on their modules and the cash_accounts read runs against the database (no row: the 1930 default is
exempt)."""

import httpx
import pytest
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import unattended_sweep
from api.reconciliation.bank_reconciliation import ReconciliationMatch, ReconciliationRunResult
from api.reconciliation.unattended_sweep import SweepAccountResult, UnattendedSweepResult
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder, anonymous, make_viewer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/reconciliation/bank/run"
PAIR = {"transaction_id": "11111111-1111-4111-8111-111111111111", "journal_entry_id": "22222222-2222-4222-8222-222222222222"}


class Mocks:
  def __init__(self) -> None:
    self.run = Recorder(ReconciliationRunResult())
    self.sweep = Recorder(UnattendedSweepResult())


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()
  monkeypatch.setattr(bank, "run_reconciliation", m.run)
  monkeypatch.setattr(unattended_sweep, "run_unattended_reconciliation_sweep", m.sweep)
  return m


class TestBankRunRoute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, tenant: Seeded, mocks: Mocks) -> None:
    res = await anonymous(app, "POST", URL, json={"dry_run": True})
    assert res.status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await make_viewer(session, tenant)
    res = await client.post(URL, json={"dry_run": True})
    assert res.status_code == 403

  async def test_rejects_an_out_of_range_confidence_threshold_with_400(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"dry_run": False, "confidence_threshold": 1.5})
    assert res.status_code == 400
    assert mocks.run.calls == []

  async def test_rejects_a_negative_confidence_threshold_with_400(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"dry_run": False, "confidence_threshold": -0.1})
    assert res.status_code == 400
    assert mocks.run.calls == []

  async def test_passes_confidence_threshold_and_selected_matches_through(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"dry_run": False, "confidence_threshold": 0.85, "selected_matches": [PAIR]})
    assert res.status_code == 200
    args, kwargs = mocks.run.calls[0]
    assert (args[1], args[2]) == (tenant.company_id, tenant.user_id)
    assert kwargs["confidence_threshold"] == 0.85
    assert kwargs["apply_only"] == [{"transactionId": PAIR["transaction_id"], "journalEntryId": PAIR["journal_entry_id"]}]

  async def test_defaults_a_no_selection_apply_to_the_unattended_floor(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    """An explicit threshold always wins; without one, a no-selection apply floors at 0.9 and persists the band."""
    res = await client.post(URL, json={"dry_run": False})
    assert res.status_code == 200
    _, kwargs = mocks.run.calls[0]
    assert kwargs["confidence_threshold"] == 0.9
    assert kwargs["persist_suggestions"] is True

  async def test_rejects_a_non_default_account_with_no_cash_accounts_row(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"account_number": "1932", "dry_run": True})
    assert res.status_code == 400
    assert res.json()["error"] == "Okänt kassakonto för det här företaget"
    assert mocks.run.calls == []

  async def test_runs_on_the_default_1930_account_without_a_cash_accounts_row(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    mocks.run.result = ReconciliationRunResult(
      matches=[
        ReconciliationMatch(
          transaction={"id": "t-1", "date": "2024-06-15", "description": "Betalning", "amount": 1250},
          gl_line={"journal_entry_id": "je-1", "voucher_number": 12, "voucher_series": "A", "entry_date": "2024-06-15", "entry_description": "Kundfaktura"},
          method="exact",
          confidence=1,
        )
      ],
      applied=1,
    )
    res = await client.post(URL, json={"date_from": "2024-06-01", "date_to": "2024-06-30"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["applied"] == 1
    assert data["dry_run"] is False
    assert data["matches"][0]["transaction_id"] == "t-1"
    _, kwargs = mocks.run.calls[0]
    assert kwargs["account_number"] == "1930"
    assert kwargs["currency"] == "SEK"
    assert kwargs["dry_run"] is False
    assert kwargs["confidence_threshold"] == 0.9
    assert kwargs["persist_suggestions"] is True

  async def test_keeps_the_legacy_no_threshold_behavior_for_a_reviewed_selection(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(URL, json={"selected_matches": [PAIR]})
    assert res.status_code == 200
    _, kwargs = mocks.run.calls[0]
    assert len(kwargs["apply_only"]) == 1
    # Reviewed pairs: no floor, no suggestion persistence (the TS left both options unset).
    assert kwargs["confidence_threshold"] is None
    assert kwargs["persist_suggestions"] is False

  async def test_routes_all_accounts_to_the_per_account_sweep(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    mocks.sweep.result = UnattendedSweepResult(
      accounts=[SweepAccountResult(None, "1930", "SEK", applied=3, suggested=1), SweepAccountResult(None, "1931", "SEK", applied=1, suggested=0)],
      applied=4,
      errors=0,
      skipped_below_threshold=1,
      suggested=1,
      unmatched=2,
    )
    res = await client.post(URL, json={"all_accounts": True})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["applied"], data["suggested"], data["unmatched"]) == (4, 1, 2)
    args, kwargs = mocks.sweep.calls[0]
    assert (args[1], args[2]) == (tenant.company_id, tenant.user_id)
    assert kwargs == {"date_from": None, "date_to": None}
    assert mocks.run.calls == []

  async def test_rejects_all_accounts_combined_with_dry_run(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    """The sweep has no preview form and must never apply on a requested preview."""
    res = await client.post(URL, json={"all_accounts": True, "dry_run": True})
    assert res.status_code == 400
    assert mocks.sweep.calls == []
    assert mocks.run.calls == []

  async def test_rejects_all_accounts_combined_with_account_number_or_selected_matches(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    for body in (
      {"all_accounts": True, "account_number": "1930"},
      {"all_accounts": True, "confidence_threshold": 0.85},
      {"all_accounts": True, "selected_matches": [PAIR]},
    ):
      res = await client.post(URL, json=body)
      assert res.status_code == 400
    assert mocks.sweep.calls == []
