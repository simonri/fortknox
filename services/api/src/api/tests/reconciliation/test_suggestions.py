"""src/lib/reconciliation/__tests__/suggestions.test.ts, on real rows: the suggested transactions, their verifikat and
cash accounts are in the database, and manualLink runs for real (wrapped to record its arguments) except where the TS
case has it refuse. The contract under test: every pair is revalidated at confirm time (row state, voucher consumption,
and the voucher's bank-leg amount and direction), stale pairs are skipped (never failing the batch), and a verifikat
cannot be consumed twice within one bulk confirm. The cases that need the bank leg's holders
(lib/transactions/voucher-bank-leg.ts, banking.api.19) or manualLink's evidence (reconciliation.delta.04) are
behind_pin on suggestions.ts."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import suggestions
from api.reconciliation.suggestions import SuggestionSkip, confirm_journal_entry_suggestions, reject_journal_entry_suggestions
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.fakes import MatchLog, install_fakes
from api.tests.reconciliation.rows import L, cash_account, entry, junction, transaction, tx_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def at_pin(reason: str) -> pytest.MarkDecorator:
  return behind_pin("files", "src/lib/reconciliation/suggestions.ts", reason)


@pytest.fixture
def match_log(monkeypatch: pytest.MonkeyPatch) -> MatchLog:
  return install_fakes(monkeypatch)


@pytest.fixture
def manual_link(monkeypatch: pytest.MonkeyPatch) -> Recorder:
  """manualLink, recording each call and running the real one."""
  real = bank.manual_link
  recorder = Recorder()

  async def recorded(*args: Any, **kwargs: Any) -> Any:
    await recorder(*args, **kwargs)
    return await real(*args, **kwargs)

  monkeypatch.setattr(bank, "manual_link", recorded)
  return recorder


async def voucher(session: AsyncSession, s: Seeded, account: str = "1930", credit: str | int = 1000, number: int = 1) -> UUID:
  """A posted verifikat paying out `credit` from `account` (the bank leg agreeing with a -1000 row)."""
  return await entry(session, s, number, (L("5010", debit_amount=credit), L(account, credit_amount=credit)), on=date(2026, 6, 12))


async def suggested(
  session: AsyncSession, s: Seeded, je: UUID | None, *, amount: str | int = -1000, cash: UUID | None = None, linked_to: UUID | None = None
) -> str:
  """suggestionRow: a -1000 SEK row suggesting `je` by auto_date_range at 0.85."""
  tx = await transaction(session, s, amount, date(2026, 6, 14), cash_account_id=cash, journal_entry_id=linked_to)
  if je is not None:
    await session.execute(
      text("""
        UPDATE transactions SET potential_journal_entry_id = :je, potential_match_method = 'auto_date_range', potential_match_confidence = 0.85
         WHERE id = :t
      """),
      {"je": je, "t": tx},
    )
  return str(tx)


def link_args(recorder: Recorder) -> list[tuple[Any, ...]]:
  return [call[0][1:] for call in recorder.calls]


class TestConfirmJournalEntrySuggestions:
  async def test_confirms_a_valid_suggestion_via_manual_link_against_the_rows_own_settlement_account(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    ca = await cash_account(session, tenant.company_id, "1932")
    je = await voucher(session, tenant, "1932")
    tx = await suggested(session, tenant, je, cash=ca)

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert result.confirmed == [tx]
    assert result.skipped == []
    assert link_args(manual_link) == [(tenant.company_id, tx, str(je), tenant.user_id, "1932")]
    [(user, logged_tx, action, opts)] = match_log.calls
    assert (user, logged_tx, action) == (tenant.user_id, tx, "linked_to_existing_voucher")
    assert (opts["matchMethod"], opts["matchConfidence"]) == ("auto_date_range", 0.85)
    assert (await tx_row(session, UUID(tx)))["journal_entry_id"] == str(je)

  async def test_the_link_says_a_person_confirmed_it(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder) -> None:
    """The TS asserts CONFIRMED as manualLink's last argument in three cases; here it is read off the linked row."""
    assert (await self.stored_basis(session, tenant))[0] == "user_confirmed"

  @at_pin("manual_link stores the matcher and its score as the evidence")
  async def test_the_link_keeps_the_matchers_suggestion_as_its_evidence(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    evidence = (await self.stored_basis(session, tenant))[1]
    assert (evidence["rule_id"], evidence["score"]) == ("auto_date_range", 0.85)

  async def stored_basis(self, session: AsyncSession, s: Seeded) -> tuple[str | None, Any]:
    tx = await suggested(session, s, await voucher(session, s))
    await confirm_journal_entry_suggestions(session, s.company_id, s.user_id, [tx])
    row = (await session.execute(text("SELECT link_basis, link_evidence FROM transactions WHERE id = :t"), {"t": UUID(tx)})).one()
    return row.link_basis, row.link_evidence

  async def test_skips_a_transaction_whose_suggested_verifikat_is_already_consumed(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    je = await voucher(session, tenant)
    await transaction(session, tenant, -1000, date(2026, 6, 13), journal_entry_id=je)  # someone already settles it
    tx = await suggested(session, tenant, je)

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert result.confirmed == []
    assert result.skipped == [SuggestionSkip(tx, "voucher_consumed")]
    assert manual_link.calls == []

  @at_pin("holders are read by pointer and by bank_line slice")
  async def test_skips_a_verifikat_a_bulk_booked_row_holds_through_a_bank_line_slice(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    """The pointer alone missed it (GitHub #3507)."""
    ca = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    je = await voucher(session, tenant)
    bulk = await transaction(session, tenant, -1000, date(2026, 6, 13), cash_account_id=ca)
    await junction(session, tenant, bulk, je, -1000)
    tx = await suggested(session, tenant, je, cash=ca)

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert result.skipped == [SuggestionSkip(tx, "voucher_consumed")]
    assert manual_link.calls == []

  @at_pin("only holders on the row's own account count")
  async def test_does_not_count_the_other_leg_of_a_transfer_a_row_on_another_cash_account(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    ca = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    other = await cash_account(session, tenant.company_id, "1931")
    je = await entry(session, tenant, 1, (L("1931", debit_amount=1000), L("1930", credit_amount=1000)), on=date(2026, 6, 12))
    await transaction(session, tenant, 1000, date(2026, 6, 13), cash_account_id=other, journal_entry_id=je)
    tx = await suggested(session, tenant, je, cash=ca)

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert result.confirmed == [tx]

  async def test_reports_a_room_refusal_of_manual_link_as_voucher_consumed(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Another row won the verifikat meanwhile."""
    je = await voucher(session, tenant)
    tx = await suggested(session, tenant, je)
    message = "Verifikat A-1 bokför -1000 på 1930 ..."
    monkeypatch.setattr(bank, "manual_link", Recorder({"success": False, "error": message, "code": "VOUCHER_BANK_LEG_CONSUMED"}))

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert result.skipped == [SuggestionSkip(tx, "voucher_consumed", message)]

  async def test_never_fails_the_batch_second_row_suggesting_the_same_verifikat_is_skipped_after_the_first_consumes_it(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    ca = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    je = await voucher(session, tenant)
    tx1 = await suggested(session, tenant, je, cash=ca)
    tx2 = await suggested(session, tenant, je, cash=ca)

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx1, tx2])

    # Row 2, read after row 1 linked: the sibling-clear trigger has wiped its suggestion, so it reads as no_suggestion.
    assert result.confirmed == [tx1]
    assert result.skipped == [SuggestionSkip(tx2, "no_suggestion")]
    assert len(manual_link.calls) == 1

  async def test_reports_manual_link_refusals_as_link_failed_with_the_service_message(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    je = await voucher(session, tenant)
    tx = await suggested(session, tenant, je)
    monkeypatch.setattr(bank, "manual_link", Recorder({"success": False, "error": "Verifikationen är inte bokförd ännu."}))

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert result.confirmed == []
    assert result.skipped == [SuggestionSkip(tx, "link_failed", "Verifikationen är inte bokförd ännu.")]

  async def test_skips_not_found_and_already_linked_rows(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder) -> None:
    missing = str(uuid4())
    existing = await voucher(session, tenant, number=2)
    je = await voucher(session, tenant)
    linked = await suggested(session, tenant, je, linked_to=existing)

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [missing, linked])

    assert result.confirmed == []
    assert result.skipped == [SuggestionSkip(missing, "not_found"), SuggestionSkip(linked, "already_linked")]

  async def test_resolves_null_cash_account_id_rows_via_the_primary_cash_account_falling_back_to_1930(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    # The company's primary account is 1920, so the unassigned row must validate against 1920 (the sweep created the
    # suggestion under the primary's scope), never a hard-coded 1930.
    await cash_account(session, tenant.company_id, "1920", is_primary=True)
    je = await voucher(session, tenant, "1920")
    tx = await suggested(session, tenant, je)

    await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert link_args(manual_link) == [(tenant.company_id, tx, str(je), tenant.user_id, "1920")]

  async def test_falls_back_to_1930_when_no_primary_cash_account_exists(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    je = await voucher(session, tenant)
    tx = await suggested(session, tenant, je)

    await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert link_args(manual_link) == [(tenant.company_id, tx, str(je), tenant.user_id, "1930")]

  async def test_skips_with_amount_mismatch_when_the_voucher_bank_leg_no_longer_agrees_with_the_transaction(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    # Inline rattelse re-priced the voucher's bank leg from 1000 to 500 after
    # the suggestion was computed: status stays posted, so no invalidation
    # trigger fired. Confirm must refuse instead of asserting a false
    # correspondence (BFL 5 kap 7 §).
    je = await voucher(session, tenant, credit=500)
    tx = await suggested(session, tenant, je)

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert result.confirmed == []
    assert [(s.transaction_id, s.reason) for s in result.skipped] == [(tx, "amount_mismatch")]
    assert manual_link.calls == []

  async def test_skips_with_amount_mismatch_when_the_direction_flipped(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, manual_link: Recorder
  ) -> None:
    je = await voucher(session, tenant)  # credit leg = money OUT
    tx = await suggested(session, tenant, je, amount=1000)  # money IN

    result = await confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert [(s.transaction_id, s.reason) for s in result.skipped] == [(tx, "amount_mismatch")]
    assert manual_link.calls == []


class TestRejectJournalEntrySuggestions:
  async def test_clears_the_suggestion_and_logs_suggestion_cleared_with_the_previous_state(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    je = await voucher(session, tenant)
    tx = await suggested(session, tenant, je)

    result = await reject_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert result.rejected == [tx]
    [(user, logged_tx, action, opts)] = match_log.calls
    assert (user, logged_tx, action) == (tenant.user_id, tx, "suggestion_cleared")
    assert opts["previousState"]["potential_journal_entry_id"] == str(je)
    assert (await tx_row(session, UUID(tx)))["potential_journal_entry_id"] is None

  async def test_skips_rows_without_a_suggestion(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    tx = await suggested(session, tenant, None)

    result = await reject_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [tx])

    assert result.rejected == []
    assert result.skipped == [SuggestionSkip(tx, "no_suggestion")]


class TestAmountCheckInDoubles:
  """verifySuggestedAmount compares doubles: 2.011 against a 2 leg is 0.01100000000000012 apart in Node, past the 0.011
  bound (the exact Decimal difference, 0.011, is inside it); 100.011 against 100 is 0.01099999999999568, inside."""

  async def test_a_sub_ore_gap_on_the_bound_is_judged_as_node_judges_it(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je2 = await voucher(session, tenant, credit=2)
    je100 = await voucher(session, tenant, credit=100, number=3)
    assert (
      await suggestions._verify_suggested_amount(
        session, tenant.company_id, {"potential_journal_entry_id": str(je2), "currency": "SEK", "amount": Decimal("-2.011")}, "1930"
      )
      == "Beloppet stämmer inte längre med verifikationen"
    )
    assert (
      await suggestions._verify_suggested_amount(
        session, tenant.company_id, {"potential_journal_entry_id": str(je100), "currency": "SEK", "amount": Decimal("-100.011")}, "1930"
      )
      is None
    )


class TestVoucherLinesAreReadInTheCompany:
  """Addition (no TS counterpart; Accounted had RLS on journal_entry_lines): a suggestion pointing at another company's
  verifikat finds no bank leg, so it is skipped rather than compared against the stranger's lines."""

  async def test_another_companys_voucher_has_no_bank_leg(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    other = await seed_company(session)
    foreign = await voucher(session, other, credit=1000)
    tx = {"potential_journal_entry_id": str(foreign), "currency": "SEK", "amount": Decimal("-1000")}
    assert await suggestions._verify_suggested_amount(session, tenant.company_id, tx, "1930") == "Verifikationen saknar rad på 1930"
    assert await suggestions._verify_suggested_amount(session, other.company_id, tx, "1930") is None
