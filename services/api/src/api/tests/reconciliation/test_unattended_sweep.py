"""src/lib/reconciliation/__tests__/unattended-sweep.test.ts against api.reconciliation.unattended_sweep.

The fan-out contract of the shared unattended entry point: one scoped run_reconciliation per enabled cash account,
the legacy 1930/SEK fallback for companies with no cash_accounts rows, per-account failure isolation, and honest
aggregation. The cash_accounts rows are real (rolled back with the test's session); run_reconciliation is replaced,
as the TS mocked runReconciliation.
"""

from typing import Any, cast
from uuid import UUID

import pytest
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db
from api.reconciliation.bank_reconciliation import DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD, ReconciliationRunResult
from api.reconciliation.unattended_sweep import run_unattended_reconciliation_sweep, to_sweep_summary
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.rows import cash_account
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CA_1930 = UUID("11111111-1111-4111-8111-111111111111")
CA_1931 = UUID("22222222-2222-4222-8222-222222222222")
CA_1932_EUR = UUID("33333333-3333-4333-8333-333333333333")


def run_result(
  *, applied: int = 0, errors: int = 0, skipped_below_threshold: int = 0, suggested: int = 0, candidates: int = 0, proposed: int = 0
) -> ReconciliationRunResult:
  """emptyRunResult: `proposed` stands in for the TS's matches array (only its length is read)."""
  return ReconciliationRunResult(
    matches=cast(Any, list(range(proposed))),
    applied=applied,
    errors=errors,
    skipped_below_threshold=skipped_below_threshold,
    suggested=suggested,
    candidates=candidates,
  )


class RunReconciliation:
  """runReconciliationMock: records each call's keyword options; answers from `queue` in order (mockResolvedValueOnce /
  mockRejectedValueOnce), then with `default` (mockResolvedValue)."""

  def __init__(self, *queue: ReconciliationRunResult | BaseException, default: ReconciliationRunResult | None = None) -> None:
    self.queue = list(queue)
    self.default = default
    self.calls: list[dict[str, Any]] = []

  async def __call__(self, session: AsyncSession, company_id: Any, user_id: Any, **options: Any) -> ReconciliationRunResult:
    self.calls.append({"session": session, "company_id": company_id, "user_id": user_id, **options})
    answer = self.queue.pop(0) if self.queue else self.default
    if isinstance(answer, BaseException):
      raise answer
    assert answer is not None, "run_reconciliation called more times than the test queued"
    return answer


def install(monkeypatch: pytest.MonkeyPatch, mock: RunReconciliation) -> RunReconciliation:
  monkeypatch.setattr(bank, "run_reconciliation", mock)
  return mock


async def seed(session: AsyncSession, tenant: Seeded, *which: UUID) -> None:
  """The company's cash accounts, inserted in reverse so the sweep's ledger_account order is what sorts them."""
  shapes = {
    CA_1930: ("1930", "SEK", True),
    CA_1931: ("1931", "SEK", False),
    CA_1932_EUR: ("1932", "EUR", False),
  }
  for account_id in reversed(which):
    ledger, currency, primary = shapes[account_id]
    await cash_account(session, tenant.company_id, ledger, currency=currency, is_primary=primary, account_id=account_id)


def options(call: dict[str, Any]) -> dict[str, Any]:
  return {k: v for k, v in call.items() if k not in ("session", "company_id", "user_id")}


class TestRunUnattendedReconciliationSweep:
  async def test_sweeps_only_the_named_ledger_accounts_when_a_bank_sync_limits_it(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed(session, tenant, CA_1930, CA_1931, CA_1932_EUR)
    mock = install(monkeypatch, RunReconciliation(default=run_result(applied=1)))

    result = await run_unattended_reconciliation_sweep(
      session, tenant.company_id, tenant.user_id, date_from="2026-01-01", date_to="2026-06-30", ledger_accounts=["1931", "1932"]
    )

    assert [call["account_number"] for call in mock.calls] == ["1931", "1932"]
    assert result.applied == 2

  async def test_never_widens_a_limited_sweep_to_the_pooled_1930_run_when_no_named_account_has_a_row(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed(session, tenant, CA_1931)
    mock = install(monkeypatch, RunReconciliation())

    result = await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id, ledger_accounts=["1930"])

    assert mock.calls == []
    assert result.accounts == []

  async def test_hands_the_named_verifikat_down_to_every_account_run(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    """crm#1958."""
    await seed(session, tenant, CA_1930, CA_1931)
    mock = install(monkeypatch, RunReconciliation(default=run_result()))

    await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id, ledger_accounts=["1930", "1931"], journal_entry_ids=["je-1"])

    assert [call["only_journal_entry_ids"] for call in mock.calls] == [["je-1"], ["je-1"]]

  async def test_passes_no_verifikat_filter_when_the_sweep_names_none(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await seed(session, tenant, CA_1930)
    mock = install(monkeypatch, RunReconciliation(default=run_result()))

    await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id)

    assert "only_journal_entry_ids" not in mock.calls[0]

  async def test_runs_once_per_enabled_cash_account_with_that_accounts_scope(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed(session, tenant, CA_1930, CA_1931, CA_1932_EUR)
    mock = install(monkeypatch, RunReconciliation(default=run_result()))

    result = await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id, date_from="2026-01-01", date_to="2026-06-30")

    assert len(mock.calls) == 3
    for call in mock.calls:
      assert call["session"] is session
      assert call["company_id"] == tenant.company_id
      assert call["user_id"] == tenant.user_id
    common = {
      "date_from": "2026-01-01",
      "date_to": "2026-06-30",
      "confidence_threshold": DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD,
      "persist_suggestions": True,
    }
    # Primary 1930: claims unassigned NULL-cash_account_id rows.
    assert options(mock.calls[0]) == {
      **common,
      "account_number": "1930",
      "currency": "SEK",
      "cash_account_id": str(CA_1930),
      "include_unassigned": True,
    }
    # Non-primary same-currency 1931: strict scope, never claims NULL rows.
    assert options(mock.calls[1]) == {
      **common,
      "account_number": "1931",
      "currency": "SEK",
      "cash_account_id": str(CA_1931),
      "include_unassigned": False,
    }
    # Foreign account reconciles in its own currency.
    assert options(mock.calls[2]) == {
      **common,
      "account_number": "1932",
      "currency": "EUR",
      "cash_account_id": str(CA_1932_EUR),
      "include_unassigned": False,
    }
    assert len(result.accounts) == 3

  async def test_falls_back_to_a_single_legacy_1930_sek_run_when_the_company_has_no_cash_accounts_rows(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    mock = install(monkeypatch, RunReconciliation(default=run_result(applied=2)))

    result = await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id)

    assert len(mock.calls) == 1
    assert options(mock.calls[0]) == {
      "date_from": None,
      "date_to": None,
      "account_number": "1930",
      "currency": "SEK",
      "cash_account_id": None,
      "include_unassigned": True,
      "confidence_threshold": DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD,
      "persist_suggestions": True,
    }
    assert result.applied == 2
    assert result.accounts[0].cash_account_id is None

  async def test_aggregates_per_account_results_into_sweep_totals(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await seed(session, tenant, CA_1930, CA_1931)
    install(
      monkeypatch,
      RunReconciliation(run_result(applied=3, skipped_below_threshold=2, proposed=5), run_result(applied=1, errors=1, proposed=2)),
    )

    result = await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id)

    assert result.applied == 4
    assert result.errors == 1
    assert result.skipped_below_threshold == 2
    assert (result.accounts[0].account_number, result.accounts[0].applied, result.accounts[0].proposed) == ("1930", 3, 5)
    assert (result.accounts[1].account_number, result.accounts[1].applied, result.accounts[1].proposed) == ("1931", 1, 2)

  async def test_aggregates_suggested_and_derives_unmatched_from_the_candidate_pool(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed(session, tenant, CA_1930, CA_1931)
    install(
      monkeypatch,
      RunReconciliation(
        run_result(applied=5, suggested=2, candidates=10, proposed=7),
        run_result(applied=1, suggested=0, candidates=3, proposed=1),
      ),
    )

    result = await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id)

    assert result.applied == 6
    assert result.suggested == 2
    # 13 candidates, 6 auto-linked, 2 suggested: 5 rows left for the backstop.
    assert result.unmatched == 5

  async def test_one_account_failing_does_not_abort_the_others_the_failure_counts_as_one_error(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed(session, tenant, CA_1930, CA_1931)
    mock = install(monkeypatch, RunReconciliation(RuntimeError("transient"), run_result(applied=2, proposed=2)))

    result = await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id)

    assert len(mock.calls) == 2
    assert result.errors == 1
    assert result.applied == 2
    assert (result.accounts[0].account_number, result.accounts[0].applied, result.accounts[0].errors) == ("1930", 0, 1)
    assert (result.accounts[1].account_number, result.accounts[1].applied, result.accounts[1].errors) == ("1931", 2, 0)

  async def test_throws_when_the_cash_accounts_lookup_fails_never_degrades_to_the_pooled_run(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    mock = install(monkeypatch, RunReconciliation(default=run_result()))

    async def denied(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
      raise RuntimeError("rls denied")

    monkeypatch.setattr(db, "rows", denied)

    with pytest.raises(RuntimeError, match="Kunde inte hämta kassakonton"):
      await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id)
    assert mock.calls == []

  async def test_carries_errors_into_the_stamped_summary_so_a_crashed_account_never_reads_as_all_done(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed(session, tenant, CA_1930, CA_1931)
    install(
      monkeypatch,
      RunReconciliation(
        run_result(applied=5, candidates=5, proposed=5),
        # 1931 throws: its candidates never enter the pool, so unmatched: 0 would be a lie without the errors field.
        RuntimeError("transient"),
      ),
    )

    result = await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id, date_from="2026-01-01", date_to="2026-06-30")
    summary = to_sweep_summary(result, date_from="2026-01-01", date_to="2026-06-30")

    assert summary["auto_linked"] == 5
    assert summary["unmatched"] == 0
    assert summary["errors"] == 1
    assert summary["date_from"] == "2026-01-01"

  async def test_honors_an_explicit_confidence_threshold_override(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await seed(session, tenant, CA_1930)
    mock = install(monkeypatch, RunReconciliation(default=run_result()))

    await run_unattended_reconciliation_sweep(session, tenant.company_id, tenant.user_id, confidence_threshold=0.95)

    assert len(mock.calls) == 1
    assert mock.calls[0]["confidence_threshold"] == 0.95
