"""Port of src/lib/invoices/__tests__/already-explained-guard.test.ts (21 cases): the binding rules, the fail-open
contract and the behandlingshistorik record an honoured override leaves. The detectors are the TS's mocks (they are
duplicate-payment-detection's, pinned by its own suite); the record is the real processing_history row."""

import re
from datetime import datetime
from typing import Any
from uuid import uuid4

import pytest
from api.audit import processing_history
from api.invoices import already_explained_guard as guard
from api.invoices import service as invoices_service
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

JE_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
JE_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
JE_C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
TX_ID = "11111111-1111-4111-8111-111111111111"

SET: dict[str, Any] = {
  "vouchers": [
    {
      "journal_entry_id": JE_A,
      "voucher_label": "A57",
      "voucher_series": "A",
      "voucher_number": 57,
      "entry_date": "2026-07-31",
      "description": "Inbetalning kundfaktura 063",
      "source_type": "invoice_paid",
      "amount": 62500,
      "bank_account_number": "1930",
    },
    {
      "journal_entry_id": JE_B,
      "voucher_label": "A58",
      "voucher_series": "A",
      "voucher_number": 58,
      "entry_date": "2026-07-31",
      "description": "Inbetalning kundfaktura 064",
      "source_type": "invoice_paid",
      "amount": 25750,
      "bank_account_number": "1930",
    },
  ],
  "total": 88250,
  "bank_account_number": "1930",
  "same_date": True,
}

CANDIDATE: dict[str, Any] = {
  "journal_entry_id": JE_A,
  "voucher_label": "A12",
  "entry_date": "2026-05-15",
  "description": "Inbetalning faktura",
  "amount": 1000,
  "bank_account_number": "1930",
  "reason": "exact_amount_same_date",
  "amount_verified": True,
  "unverified_reason": None,
}


class Detector:
  """A mocked detector: records its calls and answers `result`, or raises `error`."""

  def __init__(self) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.result: Any = None
    self.error: Exception | None = None

  async def __call__(self, *args: Any) -> Any:
    self.calls.append(args)
    if self.error is not None:
      raise self.error
    return self.result


class Errors(list[BaseException]):
  def __call__(self, err: BaseException) -> None:
    self.append(err)


@pytest.fixture
def detect_set(monkeypatch: pytest.MonkeyPatch) -> Detector:
  detector = Detector()
  monkeypatch.setattr(invoices_service, "detect_explaining_voucher_set_for_transaction", detector)
  return detector


@pytest.fixture
def detect_candidate(monkeypatch: pytest.MonkeyPatch) -> Detector:
  detector = Detector()
  monkeypatch.setattr(invoices_service, "detect_duplicate_payment_voucher", detector)
  return detector


async def dismissal_rows(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT * FROM processing_history WHERE company_id = :c AND event_type = 'BankTransactionDuplicateDismissed'"), {"c": company_id}
  )
  return [dict(r) for r in rows.mappings()]


class TestBindExplainedOverride:
  def test_is_clear_when_nothing_explains_the_row_whatever_the_override_says(self) -> None:
    assert guard.bind_explained_override(None, {}) == {"status": "clear"}
    assert guard.bind_explained_override(None, {"force": True, "expected_journal_entry_ids": [JE_A]}) == {"status": "clear"}

  def test_blocks_a_set_without_force_and_says_force_was_not_attempted(self) -> None:
    assert guard.bind_explained_override(SET, {}) == {"status": "blocked", "set": SET, "force_rejected": False}
    # force without ids is no binding at all.
    assert guard.bind_explained_override(SET, {"force": True}) == {"status": "blocked", "set": SET, "force_rejected": True}

  def test_honours_force_only_for_exactly_the_detected_ids_in_any_order(self) -> None:
    assert guard.bind_explained_override(SET, {"force": True, "expected_journal_entry_ids": [JE_B, JE_A]}) == {"status": "overridden", "set": SET}

  def test_refuses_a_subset_a_superset_and_a_swapped_id(self) -> None:
    for ids in ([JE_A], [JE_A, JE_B, JE_C], [JE_A, JE_C]):
      assert guard.bind_explained_override(SET, {"force": True, "expected_journal_entry_ids": ids}) == {"status": "blocked", "set": SET, "force_rejected": True}

  def test_never_honours_the_ids_without_force(self) -> None:
    outcome = guard.bind_explained_override(SET, {"expected_journal_entry_ids": [JE_A, JE_B]})
    assert outcome["status"] == "blocked"
    assert outcome["force_rejected"] is False

  def test_hands_every_door_the_same_details_block(self) -> None:
    outcome = guard.bind_explained_override(SET, {"force": True, "expected_journal_entry_ids": [JE_A]})
    assert outcome["status"] == "blocked"
    assert guard.already_explained_details(outcome) == {
      "vouchers": SET["vouchers"],
      "total": 88250,
      "bank_account_number": "1930",
      "same_date": True,
      "force_rejected": True,
    }


class TestDescribeExplainingSet:
  def test_names_the_vouchers_the_account_the_date_and_the_sek_total(self) -> None:
    # sv-SE thousands separator is a (narrow) no-break space: match any space.
    assert re.fullmatch(r"A57 \+ A58 \(1930, 2026-07-31, 88\s250,00 kr\)", guard.describe_explaining_set(SET))

  def test_spells_out_a_date_range_when_the_vouchers_are_spread(self) -> None:
    spread = {**SET, "same_date": False, "vouchers": [SET["vouchers"][0], {**SET["vouchers"][1], "entry_date": "2026-08-02"}]}
    assert "2026-07-31 till 2026-08-02" in guard.describe_explaining_set(spread)


@pytest.mark.asyncio
class TestGuardAlreadyExplained:
  async def test_passes_the_transaction_id_or_row_straight_to_the_one_detector(self, session: AsyncSession, detect_set: Detector) -> None:
    row = {"id": TX_ID, "date": "2026-07-31", "amount": 88250, "currency": "SEK", "cash_account_id": "ca-1"}
    await guard.guard_already_explained(session, "company-1", row, {})
    assert detect_set.calls[-1] == (session, "company-1", row)
    await guard.guard_already_explained(session, "company-1", TX_ID, {})
    assert detect_set.calls[-1] == (session, "company-1", TX_ID)

  async def test_binds_the_override_to_the_detected_set(self, session: AsyncSession, detect_set: Detector) -> None:
    detect_set.result = SET
    assert (await guard.guard_already_explained(session, "company-1", TX_ID, {}))["status"] == "blocked"
    forced = await guard.guard_already_explained(session, "company-1", TX_ID, {"force": True, "expected_journal_entry_ids": [JE_A, JE_B]})
    assert forced["status"] == "overridden"

  async def test_fails_open_when_the_detector_throws_without_force_and_reports_the_miss(self, session: AsyncSession, detect_set: Detector) -> None:
    boom = RuntimeError("ledger scan timed out")
    detect_set.error = boom
    errors = Errors()
    assert await guard.guard_already_explained(session, "company-1", TX_ID, {}, {"onDetectError": errors}) == {"status": "clear"}
    assert errors == [boom]

  async def test_refuses_a_forced_override_it_cannot_re_verify(self, session: AsyncSession, detect_set: Detector) -> None:
    boom = RuntimeError("ledger scan timed out")
    detect_set.error = boom
    errors = Errors()
    outcome = await guard.guard_already_explained(
      session, "company-1", TX_ID, {"force": True, "expected_journal_entry_ids": [JE_A, JE_B]}, {"onDetectError": errors}
    )
    assert outcome == {"status": "unverifiable", "error": boom}
    assert errors == [boom]


@pytest.mark.asyncio
class TestRecordExplainedOverride:
  async def test_writes_a_pii_free_bank_transaction_duplicate_dismissed_record_naming_the_vouchers(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    actor = {"type": "user", "id": str(c.user_id)}

    await guard.record_explained_override(session, c.company_id, TX_ID, SET, {"actor": actor, "via": "dashboard_force"})

    rows = await dismissal_rows(session, c.company_id)
    assert len(rows) == 1
    record = rows[0]
    assert str(record["correlation_id"]) == TX_ID
    assert record["aggregate_type"] == "BankTransaction"
    assert str(record["aggregate_id"]) == TX_ID
    assert record["actor"] == actor
    assert record["payload"] == {
      "transaction_id": TX_ID,
      "dismissed_journal_entry_ids": [JE_A, JE_B],
      "dismissed_voucher_labels": ["A57", "A58"],
      "total_ore": 8825000,
      "bank_account_number": "1930",
      "same_date": True,
      "via": "dashboard_force",
    }
    # Descriptions can carry counterparty names: they never enter the record.
    assert "kundfaktura" not in str(record["payload"])
    assert isinstance(record["occurred_at"], datetime)

  async def test_is_best_effort_a_failed_append_is_reported_never_thrown(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    boom = RuntimeError("insert failed")

    async def failing(*_: Any) -> Any:
      raise boom

    monkeypatch.setattr(processing_history, "append_processing_history_with_session", failing)
    errors = Errors()
    assert await guard.record_explained_override(session, uuid4(), TX_ID, SET, {"actor": {"type": "user", "id": "user-1"}, "via": "x"}, errors) is None
    assert errors == [boom]


class TestBindDuplicateCandidateOverride:
  def test_is_clear_with_no_candidate_and_no_force(self) -> None:
    assert guard.bind_duplicate_candidate_override(None, {}) == {"status": "clear"}

  def test_blocks_a_candidate_without_force(self) -> None:
    assert guard.bind_duplicate_candidate_override(CANDIDATE, {}) == {"status": "blocked", "candidate": CANDIDATE}
    assert guard.bind_duplicate_candidate_override(CANDIDATE, {"expected_journal_entry_id": JE_A}) == {"status": "blocked", "candidate": CANDIDATE}

  def test_honours_force_only_for_the_exact_candidate_echoed_back(self) -> None:
    assert guard.bind_duplicate_candidate_override(CANDIDATE, {"force": True, "expected_journal_entry_id": JE_A}) == {
      "status": "overridden",
      "candidate": CANDIDATE,
    }

  def test_treats_a_stale_id_a_missing_id_and_a_vanished_candidate_as_a_mismatch(self) -> None:
    assert guard.bind_duplicate_candidate_override(CANDIDATE, {"force": True, "expected_journal_entry_id": JE_B}) == {
      "status": "mismatch",
      "expected_journal_entry_id": JE_B,
      "detected_journal_entry_id": JE_A,
    }
    assert guard.bind_duplicate_candidate_override(CANDIDATE, {"force": True}) == {
      "status": "mismatch",
      "expected_journal_entry_id": None,
      "detected_journal_entry_id": JE_A,
    }
    assert guard.bind_duplicate_candidate_override(None, {"force": True, "expected_journal_entry_id": JE_A}) == {
      "status": "mismatch",
      "expected_journal_entry_id": JE_A,
      "detected_journal_entry_id": None,
    }


TX = {"id": TX_ID, "date": "2026-05-15", "amount": 1000, "currency": "EUR", "amount_sek": 11500, "exchange_rate": 11.5}


@pytest.mark.asyncio
class TestGuardDuplicatePaymentVoucher:
  async def test_feeds_the_sek_conversion_fields_to_the_detector(self, session: AsyncSession, detect_candidate: Detector) -> None:
    assert await guard.guard_duplicate_payment_voucher(session, "company-1", TX, {}) == {"status": "clear"}
    assert detect_candidate.calls == [
      (
        session,
        {
          "companyId": "company-1",
          "transactionId": TX_ID,
          "transactionDate": "2026-05-15",
          "transactionAmount": 1000,
          "transactionCurrency": "EUR",
          "transactionAmountSek": 11500,
          "transactionExchangeRate": 11.5,
          "cashAccountId": None,
        },
      )
    ]

  async def test_scopes_the_detector_to_the_rows_own_cash_account(self, session: AsyncSession, detect_candidate: Detector) -> None:
    await guard.guard_duplicate_payment_voucher(session, "company-1", {**TX, "cash_account_id": "ca-stripe"}, {})
    ((_, args),) = detect_candidate.calls
    assert args["cashAccountId"] == "ca-stripe"

  async def test_fails_open_without_force_but_refuses_an_override_it_cannot_re_verify(self, session: AsyncSession, detect_candidate: Detector) -> None:
    detect_candidate.error = RuntimeError("scan failed")
    errors = Errors()
    assert await guard.guard_duplicate_payment_voucher(session, "company-1", TX, {}, {"onDetectError": errors}) == {"status": "clear"}
    forced = await guard.guard_duplicate_payment_voucher(
      session, "company-1", TX, {"force": True, "expected_journal_entry_id": JE_A}, {"onDetectError": errors}
    )
    assert forced == {"status": "mismatch", "expected_journal_entry_id": JE_A, "detected_journal_entry_id": None}
    assert len(errors) == 2


@pytest.mark.asyncio
class TestRecordDuplicateCandidateOverride:
  async def test_writes_the_singular_dismissal_shape_categorize_core_uses(self, session: AsyncSession) -> None:
    c = await seed_company(session)

    await guard.record_duplicate_candidate_override(
      session, c.company_id, TX_ID, CANDIDATE, {"actor": {"type": "user", "id": str(c.user_id)}, "via": "pending_operation_force"}
    )

    (record,) = await dismissal_rows(session, c.company_id)
    assert str(record["aggregate_id"]) == TX_ID
    assert record["payload"] == {
      "transaction_id": TX_ID,
      "dismissed_journal_entry_id": JE_A,
      "dismissed_voucher_label": "A12",
      "amount_ore": 100000,
      "entry_date": "2026-05-15",
      "amount_verified": True,
      "unverified_reason": None,
      "via": "pending_operation_force",
    }
