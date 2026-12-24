"""Port of src/lib/expenses/__tests__/claim-verifikat-reversal.test.ts (8 cases, one over four run statuses). A storno of an
expense claim's verifikat is refused before the storno while the claim stands, and the refusal names what works for the
claim as Ta bort answers it: Ta bort for a registered claim on no payslip or on a draft run's, Rätta for a claim paid out or
on the payslip of a run past draft. Ta bort's own storno passes expense_claim_removal, tested with the hook list.

The mocked Supabase client is real rows; a failed read is injected at the statement."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.accounts.ops import DbResult
from api.bookkeeping.service import PaidExpenseClaimStornoError, RegisteredExpenseClaimStornoError
from api.common.error_messages import get_error_message
from api.expenses import claim_verifikat_reversal
from api.expenses.claim_verifikat_reversal import assert_expense_claim_verifikat_reversible
from api.models.user import User
from api.salary import expense_claim_payout_state
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.purchasing.test_expense_claim_routes import insert_claim
from api.tests.purchasing.test_expense_claims_service import payslip_line, recorded
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def entry(session: AsyncSession, company: UUID, user: User) -> str:
  return str(await posted_entry(session, company, user))


def _tables(statements: list[str]) -> list[str]:
  return [table for s in statements for table in ("expense_claims", "salary_line_items") if f"FROM {table}" in s]


class TestAssertExpenseClaimVerifikatReversible:
  async def test_refuses_the_verifikat_of_a_registered_claim_on_no_payslip_naming_ta_bort(
    self, session: AsyncSession, company: UUID, user: User, entry: str
  ) -> None:
    claim = await insert_claim(session, company, user, journal_entry_id=entry)
    with pytest.raises(RegisteredExpenseClaimStornoError) as refusal:
      await assert_expense_claim_verifikat_reversible(session, company, entry)
    assert (refusal.value.code, refusal.value.expenseClaimId) == ("EXPENSE_CLAIM_STORNO_REGISTERED", str(claim))  # type: ignore[attr-defined]

  async def test_refuses_it_on_a_draft_runs_payslip_naming_ta_bort_which_takes_the_line_off(
    self, session: AsyncSession, company: UUID, user: User, entry: str
  ) -> None:
    claim = await insert_claim(session, company, user, journal_entry_id=entry)
    await payslip_line(session, company, user, claim, "draft")
    with pytest.raises(RegisteredExpenseClaimStornoError):
      await assert_expense_claim_verifikat_reversible(session, company, entry)

  @pytest.mark.parametrize("run_status", ["review", "approved", "paid", "booked"])
  async def test_refuses_it_on_the_payslip_of_a_run_past_draft_naming_ratta(
    self, session: AsyncSession, company: UUID, user: User, entry: str, run_status: str
  ) -> None:
    claim = await insert_claim(session, company, user, journal_entry_id=entry)
    await payslip_line(session, company, user, claim, run_status)
    with pytest.raises(PaidExpenseClaimStornoError) as refusal:
      await assert_expense_claim_verifikat_reversible(session, company, entry)
    assert (refusal.value.code, refusal.value.expenseClaimId) == ("EXPENSE_CLAIM_STORNO_PAID", str(claim))  # type: ignore[attr-defined]

  async def test_refuses_the_verifikat_of_a_paid_claim_naming_ratta_without_reading_payslips(
    self, session: AsyncSession, company: UUID, user: User, entry: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_claim(session, company, user, journal_entry_id=entry, status="paid")
    with recorded(session, monkeypatch) as statements, pytest.raises(PaidExpenseClaimStornoError):
      await assert_expense_claim_verifikat_reversible(session, company, entry)
    assert _tables(statements) == ["expense_claims"]

  async def test_lets_a_verifikat_no_claim_points_at_through(
    self, session: AsyncSession, company: UUID, user: User, entry: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """A removed claim, or one pointing at its correction."""
    await insert_claim(session, company, user, journal_entry_id=await posted_entry(session, company, user))
    with recorded(session, monkeypatch) as statements:
      await assert_expense_claim_verifikat_reversible(session, company, entry)
    assert _tables(statements) == ["expense_claims"]

  async def test_reads_company_scoped_by_the_claim_pointer_and_the_payslip_line_through_the_one_reader(
    self, session: AsyncSession, company: UUID, user: User, entry: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    claim = await insert_claim(session, company, user, journal_entry_id=entry)
    asked: list[tuple[Any, list[str]]] = []
    real = expense_claim_payout_state.read_payslip_lines_for_claims

    async def read(session_: Any, company_id: Any, claim_ids: Any) -> Any:
      asked.append((company_id, list(claim_ids)))
      return await real(session_, company_id, claim_ids)

    monkeypatch.setattr(expense_claim_payout_state, "read_payslip_lines_for_claims", read)
    # Another company does not see the claim.
    await assert_expense_claim_verifikat_reversible(session, await make_company(session, user), entry)
    assert asked == []
    with pytest.raises(RegisteredExpenseClaimStornoError):
      await assert_expense_claim_verifikat_reversible(session, company, entry)
    assert asked == [(company, [str(claim)])]

  async def test_raises_on_a_failed_read_unknown_is_never_reversible(
    self, session: AsyncSession, company: UUID, user: User, entry: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_claim(session, company, user, journal_entry_id=entry)

    async def failed(*_args: Any) -> DbResult:
      return DbResult([], RuntimeError("boom"))  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
      patch.setattr(claim_verifikat_reversal, "attempt", failed)
      with pytest.raises(RuntimeError, match="lookup by voucher failed"):
        await assert_expense_claim_verifikat_reversible(session, company, entry)
    monkeypatch.setattr(expense_claim_payout_state, "attempt", failed)
    with pytest.raises(expense_claim_payout_state.ExpenseClaimReadError, match="payslip lines"):
      await assert_expense_claim_verifikat_reversible(session, company, entry)

  async def test_names_ta_bort_for_a_registered_claim_and_ratta_for_a_paid_one_in_swedish_and_in_english(self) -> None:
    registered = RegisteredExpenseClaimStornoError("claim-1")
    assert "Ta bort utlägget i stället" in get_error_message(registered)
    assert "Delete the claim instead" in get_error_message(registered, locale="en")

    paid = PaidExpenseClaimStornoError("claim-1")
    assert "rätta verifikationen (Rätta)" in get_error_message(paid)
    assert "Ta bort" not in get_error_message(paid)
    assert "correct the voucher" in get_error_message(paid, locale="en")
