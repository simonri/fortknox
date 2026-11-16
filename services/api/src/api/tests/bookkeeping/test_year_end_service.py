"""Port of src/lib/core/bookkeeping/__tests__/year-end-service.test.ts (validateYearEndReadiness, previewYearEndClosing)
against the real database.

The TS fed each query a queued result; here the books are real rows (periods, verifikat, voucher sequences, gap
explanations, invoices, payments, cut-off markers) and the readiness check reads them. What the TS mocked from other
modules or modules beside the service (the trial balance, priorResultCarry, countUnbookedInPeriod, findNextPeriod,
the currency revaluation preview) is replaced the same way with monkeypatch; the rest runs for real.
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import year_end_service
from api.bookkeeping.kontantmetod_cutoff import (
  KONTANTMETOD_CUTOFF_DESCRIPTIONS,
  CutoffReceivable,
  build_cutoff_lines,
  kontantmetod_cutoff_suspended_message_sv,
  reverse_lines,
)
from api.bookkeeping.period_service import UnbookedInPeriod
from api.bookkeeping.prior_result import PriorResultCarry
from api.currency import revaluation
from api.reports import service as reports
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_user,
  scalar,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PERIOD_END = "2024-12-31"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)


@dataclass
class Calls:
  args: list[tuple[Any, ...]]


async def books(session: AsyncSession, *, entity_type: str = "aktiebolag", period_end: str = PERIOD_END, **period: Any) -> Seeded:
  """A company of the form with one fiscal year ending `period_end` (from Jan 1 the same year)."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id, "owner")
  period_id = await insert_year(session, company_id, user_id, f"{period_end[:4]}-01-01", period_end, **period)
  return Seeded(user_id, company_id, period_id)


async def insert_year(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  start: str,
  end: str,
  *,
  is_closed: bool = False,
  locked: bool = False,
  closing_entry_id: UUID | None = None,
  continuity_verified: bool | None = None,
  previous_period_id: UUID | None = None,
) -> UUID:
  period_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end, is_closed, closed_at, locked_at, continuity_verified,
                                  previous_period_id)
      VALUES (:id, :u, :c, :n, CAST(CAST(:s AS text) AS date), CAST(CAST(:e AS text) AS date), :closed, CASE WHEN :closed THEN now() END,
              CASE WHEN :locked THEN now() END, :cv, :prev)
    """),
    {
      "id": period_id,
      "u": user_id,
      "c": company_id,
      "n": f"FY {start[:4]}",
      "s": start,
      "e": end,
      "closed": is_closed,
      "locked": locked,
      "cv": continuity_verified,
      "prev": previous_period_id,
    },
  )
  if closing_entry_id is not None:
    await session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :e WHERE id = :id"), {"e": closing_entry_id, "id": period_id})
  return period_id


async def posted(session: AsyncSession, s: Seeded, *numbers: int, series: str = "A", entry_date: date = date(2024, 6, 1), **kw: Any) -> list[UUID]:
  return [
    await insert_posted_journal_entry(
      session, s, voucher_number=n, voucher_series=series, entry_date=entry_date, fiscal_period_id=kw.pop("fiscal_period_id", s.fiscal_period_id), **kw
    )
    for n in numbers
  ]


async def sequence(session: AsyncSession, s: Seeded, series: str, last_number: int) -> None:
  await session.execute(
    text("""
      INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number)
      VALUES (:c, :u, :p, :s, :n)
    """),
    {"c": s.company_id, "u": s.user_id, "p": s.fiscal_period_id, "s": series, "n": last_number},
  )


def trial_balance(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], *, balanced: bool = True, debit: float = 0, credit: float = 0) -> Calls:
  calls = Calls([])

  async def fake(*args: Any, **kwargs: Any) -> dict[str, Any]:
    calls.args.append(args)
    return {"rows": rows, "isBalanced": balanced, "totalDebit": debit, "totalCredit": credit}

  monkeypatch.setattr(reports, "generate_trial_balance", fake)
  return calls


def carry(monkeypatch: pytest.MonkeyPatch, value: PriorResultCarry | None) -> Calls:
  calls = Calls([])

  async def fake(*args: Any) -> PriorResultCarry | None:
    calls.args.append(args)
    return value

  monkeypatch.setattr(year_end_service, "prior_result_carry", fake)
  return calls


def unbooked(monkeypatch: pytest.MonkeyPatch, *, untriaged: int = 0, business: int = 0, raises: Exception | None = None) -> None:
  async def fake(*args: Any) -> UnbookedInPeriod:
    if raises is not None:
      raise raises
    return UnbookedInPeriod(untriaged=untriaged, business_unbooked=business)

  monkeypatch.setattr(year_end_service, "count_unbooked_in_period", fake)


def ab_carry(**over: Any) -> PriorResultCarry:
  values: dict[str, Any] = {
    "result_account": "2099",
    "result_account_name": "Årets resultat",
    "prior_result_account": "2098",
    "retained_account": "2091",
    "ib_net": 20000,
    "remaining": 20000,
    "over_moved": 0,
    "moved_by": [],
  }
  return PriorResultCarry(**{**values, **over})


def forening_carry(**over: Any) -> PriorResultCarry:
  return ab_carry(result_account="2069", prior_result_account="2068", retained_account="2067", **over)


async def validate(session: AsyncSession, s: Seeded, period_id: UUID | str | None = None) -> dict[str, Any]:
  return await year_end_service.validate_year_end_readiness(session, s.company_id, s.user_id, str(period_id or s.fiscal_period_id))


def codes(result: dict[str, Any]) -> list[str]:
  return [b["code"] for b in result["blockers"]]


def blocker(result: dict[str, Any], code: str) -> dict[str, str] | None:
  return next((b for b in result["blockers"] if b["code"] == code), None)


# ── validateYearEndReadiness ───────────────────────────────────────────────────────────────────────────────────────


class TestValidateYearEndReadiness:
  @pytest.fixture(autouse=True)
  def _clean(self, monkeypatch: pytest.MonkeyPatch) -> None:
    trial_balance(monkeypatch, [], debit=10000, credit=10000)
    unbooked(monkeypatch)

  async def test_returns_errors_when_drafts_exist(self, session: AsyncSession) -> None:
    s = await books(session)
    for _ in range(3):
      await insert_draft_journal_entry(session, s, entry_date=date(2024, 5, 1))
    result = await validate(session, s)
    assert result["ready"] is False
    assert any("utkast" in e for e in result["errors"])
    assert "DRAFT_ENTRIES" in codes(result)
    assert result["draftCount"] == 3
    # errors is the message mirror of blockers: same order, same strings.
    assert result["errors"] == [b["message"] for b in result["blockers"]]

  async def test_returns_a_coded_period_not_found_blocker_when_the_period_is_missing(self, session: AsyncSession) -> None:
    s = await books(session)
    result = await validate(session, s, uuid4())
    assert result["ready"] is False
    assert result["blockers"] == [{"code": "PERIOD_NOT_FOUND", "message": "Räkenskapsperioden hittades inte"}]
    assert result["errors"] == ["Räkenskapsperioden hittades inte"]
    assert "unbookedTransactionCount" not in result

  async def test_codes_closed_period_existing_closing_entry_and_continuity_blockers(self, session: AsyncSession) -> None:
    s = await books(session, continuity_verified=False)
    [closing] = await posted(session, s, 1, entry_date=date(2024, 12, 31), source_type="year_end")
    await session.execute(
      text("UPDATE fiscal_periods SET closing_entry_id = :e, is_closed = true, closed_at = now() WHERE id = :p"), {"e": closing, "p": s.fiscal_period_id}
    )
    result = await validate(session, s)
    assert result["ready"] is False
    assert {"PERIOD_ALREADY_CLOSED", "CLOSING_ENTRY_EXISTS", "CONTINUITY_MISMATCH"} <= set(codes(result))

  async def test_blocks_a_locked_not_closed_period_with_period_locked_and_says_to_unlock_it(self, session: AsyncSession) -> None:
    s = await books(session, locked=True)
    result = await validate(session, s)
    assert result["ready"] is False
    locked = blocker(result, "PERIOD_LOCKED")
    assert locked is not None
    assert "lås upp" in locked["message"]
    assert "låser den sedan självt" in locked["message"]
    assert locked["message"] in result["errors"]

  async def test_does_not_add_period_locked_on_a_closed_period(self, session: AsyncSession) -> None:
    s = await books(session, is_closed=True, locked=True)
    result = await validate(session, s)
    assert "PERIOD_ALREADY_CLOSED" in codes(result)
    assert "PERIOD_LOCKED" not in codes(result)

  async def test_returns_errors_when_trial_balance_is_unbalanced(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    trial_balance(monkeypatch, [], balanced=False, debit=10000, credit=9500)
    result = await validate(session, s)
    assert result["ready"] is False
    assert result["trialBalanceBalanced"] is False
    assert "Råbalansen balanserar inte: debet=10000, kredit=9500" in result["errors"]
    assert "TRIAL_BALANCE_UNBALANCED" in codes(result)

  async def test_blocks_with_prior_result_not_disposed_when_2099_still_carries_a_prior_result(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await books(session)
    carry(monkeypatch, ab_carry())
    trial_balance(
      monkeypatch,
      [{"account_number": "2099", "closing_debit": 0, "closing_credit": 20000}, {"account_number": "1930", "closing_debit": 20000, "closing_credit": 0}],
    )
    result = await validate(session, s)
    assert result["ready"] is False
    found = blocker(result, "PRIOR_RESULT_NOT_DISPOSED")
    assert found is not None
    assert found["message"] == (
      "Konto 2099 Årets resultat bär fortfarande 20 000 kr från föregående års resultat. "
      + "Flytta det till 2098 eller 2091 (resultatdisposition) innan bokslutet, annars räknas det in i årets resultat."
    )

  async def test_names_2069_2068_and_2067_for_an_ideell_forening(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session, entity_type="ideell_forening")
    carry(monkeypatch, forening_carry(ib_net=30000, remaining=30000))
    trial_balance(monkeypatch, [{"account_number": "2069", "closing_debit": 0, "closing_credit": 30000}])
    found = blocker(await validate(session, s), "PRIOR_RESULT_NOT_DISPOSED")
    assert found is not None
    assert all(account in found["message"] for account in ("2069", "2068", "2067"))

  async def test_does_not_block_or_look_up_the_form_when_the_result_account_is_empty(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    calls = carry(monkeypatch, ab_carry())
    trial_balance(monkeypatch, [{"account_number": "2099", "closing_debit": 20000, "closing_credit": 20000}])
    result = await validate(session, s)
    assert "PRIOR_RESULT_NOT_DISPOSED" not in codes(result)
    assert calls.args == []

  async def test_does_not_block_when_the_balance_is_this_years_result_booked_by_hand(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session, entity_type="ideell_forening")
    carry(monkeypatch, forening_carry(ib_net=30000, remaining=0, moved_by=["A12"]))
    trial_balance(monkeypatch, [{"account_number": "2069", "closing_debit": 0, "closing_credit": 12000}])
    assert "PRIOR_RESULT_NOT_DISPOSED" not in codes(await validate(session, s))

  OVER_DISPOSED = {"ib_net": 151986.05, "remaining": 0, "over_moved": -151274.05, "moved_by": ["A181", "A176", "A178"]}

  async def test_blocks_with_prior_result_over_disposed_the_excess_and_the_correction(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session, period_end="2022-12-31")
    carry(monkeypatch, ab_carry(**self.OVER_DISPOSED))
    trial_balance(
      monkeypatch,
      [
        {"account_number": "2099", "closing_debit": 149217.18, "closing_credit": 0},
        {"account_number": "8999", "closing_debit": 2056.87, "closing_credit": 94},
      ],
    )
    result = await validate(session, s)
    assert result["ready"] is False
    assert "PRIOR_RESULT_NOT_DISPOSED" not in codes(result)
    found = blocker(result, "PRIOR_RESULT_OVER_DISPOSED")
    assert found is not None
    message = found["message"]
    # The amount a correction must move back, not the raw 2099 balance.
    assert re.search(r"151\s180,05", message)
    assert not re.search(r"149\s217,18", message)
    assert "A181, A176, A178" in message
    assert "senast 2022-12-31" in message
    # A profit moved off too often is credited back to 2099.
    assert "debet 2098 eller 2091, kredit 2099" in message
    assert message in result["errors"]

  async def test_names_the_reverse_correction_for_a_loss_moved_off_too_often(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session, entity_type="ideell_forening")
    carry(monkeypatch, forening_carry(ib_net=-4000, remaining=0, over_moved=4000, moved_by=["A2", "A9"]))
    trial_balance(monkeypatch, [{"account_number": "2069", "closing_debit": 0, "closing_credit": 4000}])
    found = blocker(await validate(session, s), "PRIOR_RESULT_OVER_DISPOSED")
    assert found is not None
    assert "debet 2069, kredit 2068 eller 2067" in found["message"]

  async def test_does_not_block_once_a_correction_entry_moved_the_excess_back(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    carry(monkeypatch, ab_carry(**self.OVER_DISPOSED))
    trial_balance(
      monkeypatch,
      [
        {"account_number": "2099", "closing_debit": 149217.18, "closing_credit": 151180.05},
        {"account_number": "8999", "closing_debit": 2056.87, "closing_credit": 94},
      ],
    )
    assert not any(c.startswith("PRIOR_RESULT_") for c in codes(await validate(session, s)))

  async def test_does_not_block_a_prior_result_disposed_exactly_once(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    carry(monkeypatch, ab_carry(**{**self.OVER_DISPOSED, "over_moved": 0, "moved_by": ["A181"]}))
    trial_balance(
      monkeypatch,
      [{"account_number": "2099", "closing_debit": 0, "closing_credit": 1962.87}, {"account_number": "8999", "closing_debit": 1962.87, "closing_credit": 0}],
    )
    assert not any(c.startswith("PRIOR_RESULT_") for c in codes(await validate(session, s)))

  async def test_does_not_block_this_years_loss_re_homed_in_the_disposition_verifikat(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session, entity_type="ideell_forening")
    carry(monkeypatch, forening_carry(ib_net=30000, remaining=0, over_moved=-12000, moved_by=["A12"]))
    trial_balance(
      monkeypatch,
      [{"account_number": "2069", "closing_debit": 12000, "closing_credit": 0}, {"account_number": "8999", "closing_debit": 0, "closing_credit": 12000}],
    )
    assert not any(c.startswith("PRIOR_RESULT_") for c in codes(await validate(session, s)))

  async def test_looks_at_the_carry_when_only_the_hand_closed_result_makes_the_account_look_empty(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await books(session)
    calls = carry(monkeypatch, ab_carry(**{**self.OVER_DISPOSED, "ib_net": 20000, "over_moved": -20000, "moved_by": ["A1", "A5"]}))
    trial_balance(
      monkeypatch,
      [{"account_number": "2099", "closing_debit": 20000, "closing_credit": 20000}, {"account_number": "8999", "closing_debit": 20000, "closing_credit": 0}],
    )
    result = await validate(session, s)
    assert calls.args
    found = blocker(result, "PRIOR_RESULT_OVER_DISPOSED")
    assert found is not None
    assert re.search(r"20\s000", found["message"])

  async def test_returns_error_when_period_has_not_yet_ended(self, session: AsyncSession) -> None:
    s = await books(session, period_end="2099-12-31")
    result = await validate(session, s)
    assert result["ready"] is False
    assert any("slutdatumet har inte passerat" in e for e in result["errors"])
    assert "PERIOD_NOT_ENDED" in codes(result)

  async def test_blocks_when_the_period_contains_unbooked_bank_transactions(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    unbooked(monkeypatch, untriaged=2, business=1)
    result = await validate(session, s)
    assert result["ready"] is False
    assert result["unbookedTransactionCount"] == 3
    assert any("3 transaktioner i perioden saknar bokföring" in e for e in result["errors"])
    assert "UNBOOKED_TRANSACTIONS" in codes(result)
    assert result["errors"] == [b["message"] for b in result["blockers"]]

  async def test_fails_closed_when_the_unbooked_transaction_check_cannot_run(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    unbooked(monkeypatch, raises=RuntimeError("query failed"))
    result = await validate(session, s)
    assert result["ready"] is False
    assert any("Kontrollen av obokförda transaktioner kunde inte genomföras" in e for e in result["errors"])
    assert "UNBOOKED_CHECK_FAILED" in codes(result)
    assert result["errors"] == [b["message"] for b in result["blockers"]]

  async def test_warns_on_explained_voucher_gaps(self, session: AsyncSession) -> None:
    s = await books(session)
    await posted(session, s, 1, 2, 3, 4, 8, 9, 10)
    await sequence(session, s, "A", 10)
    await session.execute(
      text("""
        INSERT INTO voucher_gap_explanations (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
        VALUES (:c, :u, :p, 'A', 5, 7, 'Makulerade vid import')
      """),
      {"c": s.company_id, "u": s.user_id, "p": s.fiscal_period_id},
    )
    result = await validate(session, s)
    assert "Verifikationsnummerglapp i serie A (5-7): dokumenterat" in result["warnings"]
    assert result["voucherGaps"] == [{"gap_start": 5, "gap_end": 7, "series": "A"}]
    assert result["unexplainedGaps"] == []
    assert result["ready"] is True

  async def test_blocks_on_unexplained_voucher_gaps(self, session: AsyncSession) -> None:
    s = await books(session)
    await posted(session, s, 1, 2, 3, 4, 8, 9, 10)
    await sequence(session, s, "A", 10)
    result = await validate(session, s)
    assert result["ready"] is False
    assert "Oförklarat verifikationsnummerglapp i serie A: 5-7" in result["errors"]
    assert "UNEXPLAINED_VOUCHER_GAP" in codes(result)
    assert result["unexplainedGaps"] == [{"gap_start": 5, "gap_end": 7, "series": "A"}]

  async def test_detects_gaps_across_multiple_voucher_series(self, session: AsyncSession) -> None:
    s = await books(session)
    await posted(session, s, 1, 2, 4, 5, series="A")
    await posted(session, s, 3, series="B")
    await sequence(session, s, "A", 5)
    await sequence(session, s, "B", 3)
    result = await validate(session, s)
    assert result["voucherGaps"] == [{"gap_start": 3, "gap_end": 3, "series": "A"}, {"gap_start": 1, "gap_end": 2, "series": "B"}]
    assert len(result["unexplainedGaps"]) == 2
    assert any("serie A" in e for e in result["errors"])
    assert any("serie B" in e for e in result["errors"])

  async def test_detects_sequence_counter_mismatch_counter_behind(self, session: AsyncSession) -> None:
    s = await books(session)
    await posted(session, s, *range(1, 11))
    await sequence(session, s, "A", 5)
    result = await validate(session, s)
    assert result["ready"] is False
    assert "Nummerserien i serie A stämmer inte: räknaren står på 5 men högsta verifikationsnummer är 10" in result["errors"]
    assert "SEQUENCE_COUNTER_BEHIND" in codes(result)
    assert result["sequenceMismatches"] == [{"series": "A", "sequenceCounter": 5, "actualMax": 10}]

  async def test_warns_when_sequence_counter_is_ahead_of_actual_burned_numbers(self, session: AsyncSession) -> None:
    s = await books(session)
    await posted(session, s, *range(1, 11))
    await sequence(session, s, "A", 12)
    result = await validate(session, s)
    # The burned numbers 11-12 are no gap (they lie after the last voucher): a warning, not a blocker.
    assert result["ready"] is True
    assert "Nummerräknaren ligger före bokförda verifikationer i serie A: räknare=12, högsta verifikationsnummer=10" in result["warnings"]
    assert len(result["sequenceMismatches"]) == 1

  async def test_warns_not_errors_when_next_period_already_exists_without_ib(self, session: AsyncSession) -> None:
    s = await books(session)
    await insert_year(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", previous_period_id=s.fiscal_period_id)
    result = await validate(session, s)
    assert result["ready"] is True
    assert "Nästa räkenskapsperiod finns redan: ingående balanser bokförs i den" in result["warnings"]

  async def test_blocks_when_next_period_already_has_opening_balances_posted(self, session: AsyncSession) -> None:
    s = await books(session)
    next_id = await insert_year(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", previous_period_id=s.fiscal_period_id)
    [ib] = await posted(session, s, 1, fiscal_period_id=next_id, entry_date=date(2025, 1, 1), source_type="opening_balance")
    await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": ib, "p": next_id})
    result = await validate(session, s)
    assert result["ready"] is False
    assert "Nästa räkenskapsperiod har redan ingående balanser bokförda" in result["errors"]
    assert "NEXT_PERIOD_HAS_IB" in codes(result)


# ── validateYearEndReadiness: kontantmetoden cut-off gate ──────────────────────────────────────────────────────────


async def cash_books(session: AsyncSession, *, next_year: bool = True) -> tuple[Seeded, UUID | None]:
  s = await books(session)
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, accounting_method, entity_type) VALUES (:c, :u, 'cash', 'aktiebolag')"),
    {"c": s.company_id, "u": s.user_id},
  )
  next_id = await insert_year(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", previous_period_id=s.fiscal_period_id) if next_year else None
  return s, next_id


async def customer_invoice(session: AsyncSession, s: Seeded, **cols: Any) -> UUID:
  customer = await scalar(session, "INSERT INTO customers (user_id, company_id, name) VALUES (:u, :c, 'Kund AB') RETURNING id", u=s.user_id, c=s.company_id)
  values: dict[str, Any] = {
    "invoice_number": "F-1",
    "invoice_date": date(2024, 12, 15),
    "status": "sent",
    "total": 1250,
    "total_sek": 1250,
    "vat_amount": 250,
    "vat_amount_sek": 250,
    "vat_treatment": "standard_25",
    "document_type": "invoice",
    "currency": "SEK",
    "exchange_rate": None,
    "paid_amount": 0,
    "remaining_amount": 1250,
    "paid_at": None,
    **cols,
  }
  return await scalar(
    session,
    """
      INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, subtotal, vat_amount, total, total_sek,
                            vat_amount_sek, vat_treatment, document_type, currency, exchange_rate, paid_amount, remaining_amount, paid_at)
      VALUES (:u, :c, :cu, :invoice_number, :invoice_date, :invoice_date, :status, :total, :vat_amount, :total, :total_sek, :vat_amount_sek,
              :vat_treatment, :document_type, :currency, :exchange_rate, :paid_amount, :remaining_amount, :paid_at)
      RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    cu=customer,
    **values,
  )


class TestKontantmetodCutoffGate:
  @pytest.fixture(autouse=True)
  def _clean(self, monkeypatch: pytest.MonkeyPatch) -> None:
    trial_balance(monkeypatch, [], debit=10000, credit=10000)
    unbooked(monkeypatch)

  async def test_blocks_year_end_when_an_outstanding_invoice_has_no_matching_cut_off_pair(self, session: AsyncSession) -> None:
    s, _ = await cash_books(session)
    await customer_invoice(session, s)
    result = await validate(session, s)
    assert result["ready"] is False
    assert "KONTANTMETOD_CUTOFF_REQUIRED" in codes(result)

  async def test_clears_only_after_the_exact_cut_off_and_next_period_reversal_are_posted(self, session: AsyncSession) -> None:
    s, next_id = await cash_books(session)
    await customer_invoice(session, s)
    expected = build_cutoff_lines([CutoffReceivable(id="inv-1", reference="F-1", vat_treatment="standard_25", outstanding=1250, vat=250)], [], "aktiebolag")

    def lines_of(raw: list[dict[str, Any]]) -> list[Line]:
      return [Line(l["account_number"], debit_amount=str(l["debit_amount"]), credit_amount=str(l["credit_amount"])) for l in raw]

    [cutoff] = await posted(
      session,
      s,
      1,
      entry_date=date(2024, 12, 31),
      source_type="year_end",
      source_id=s.fiscal_period_id,
      description=KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivable"],
      lines=lines_of(expected.receivable_lines),
    )
    [reversal] = await posted(
      session,
      s,
      1,
      fiscal_period_id=next_id,
      entry_date=date(2025, 1, 1),
      source_type="year_end",
      source_id=s.fiscal_period_id,
      description=KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivableReversal"],
      lines=lines_of(reverse_lines(expected.receivable_lines)),
    )
    await sequence(session, s, "A", 1)
    for kind, entry in (("receivable", cutoff), ("receivable_reversal", reversal)):
      await session.execute(
        text("INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id) VALUES (:c, :p, :k, :e)"),
        {"c": s.company_id, "p": s.fiscal_period_id, "k": kind, "e": entry},
      )
    result = await validate(session, s)
    assert not {"KONTANTMETOD_CUTOFF_REQUIRED", "KONTANTMETOD_CUTOFF_CHECK_FAILED"} & set(codes(result))
    assert result["ready"] is True

  async def test_keeps_the_blocker_but_says_the_cut_off_is_temporarily_unavailable(self, session: AsyncSession) -> None:
    s, _ = await cash_books(session)
    await customer_invoice(session, s)
    result = await validate(session, s)
    found = blocker(result, "KONTANTMETOD_CUTOFF_REQUIRED")
    assert result["ready"] is False
    assert found is not None
    assert found["message"].startswith("1 obetalda fakturor var utestående vid periodens slut")
    assert kontantmetod_cutoff_suspended_message_sv() in found["message"]
    assert "Förhandsgranska och bokför" not in found["message"]

  async def test_says_the_same_when_the_next_fiscal_year_is_missing(self, session: AsyncSession) -> None:
    s, _ = await cash_books(session, next_year=False)
    await customer_invoice(session, s)
    found = blocker(await validate(session, s), "KONTANTMETOD_CUTOFF_REQUIRED")
    assert found is not None
    assert found["message"].startswith("Kontantmetodens bokslutsavgränsning kan inte bedömas förrän nästa räkenskapsår är upplagt.")
    assert kontantmetod_cutoff_suspended_message_sv() in found["message"]
    assert "förhandsgranska och bokför" not in found["message"].lower()

  async def test_fails_closed_when_the_cut_off_query_cannot_run(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, _ = await cash_books(session)
    await customer_invoice(session, s)

    async def failing(*args: Any, **kwargs: Any) -> Any:
      raise RuntimeError("simulated query failure on invoice_payments")

    monkeypatch.setattr(reports, "fetch_payments_as_of", failing)
    assert "KONTANTMETOD_CUTOFF_CHECK_FAILED" in codes(await validate(session, s))

  async def test_does_not_run_the_cut_off_check_on_a_closed_period(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, _ = await cash_books(session)
    await customer_invoice(session, s)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": s.fiscal_period_id})
    assessed = Calls([])

    async def spy(*args: Any) -> Any:
      assessed.args.append(args)
      raise RuntimeError("must not run")

    monkeypatch.setattr(year_end_service, "assess_kontantmetod_cutoff", spy)
    result = await validate(session, s)
    assert "PERIOD_ALREADY_CLOSED" in codes(result)
    assert not {"KONTANTMETOD_CUTOFF_REQUIRED", "KONTANTMETOD_CUTOFF_CHECK_FAILED"} & set(codes(result))
    assert assessed.args == []

  async def test_warns_without_blocking_about_invoices_settled_with_neither_a_payment_row_nor_a_date(self, session: AsyncSession) -> None:
    s, _ = await cash_books(session)
    await customer_invoice(session, s, status="paid", paid_amount=1250, remaining_amount=0)
    result = await validate(session, s)
    assert not {"KONTANTMETOD_CUTOFF_REQUIRED", "KONTANTMETOD_CUTOFF_CHECK_FAILED"} & set(codes(result))
    assert result["ready"] is True
    assert any(re.match(r"^1 faktura saknar betalningsdatum: .* per 2024-12-31 som i dag\.", w) for w in result["warnings"])


# ── validateYearEndReadiness: open FX items at balansdagen (ÅRL 4 kap. 13 §) ─────────────────────────────────────


def revaluation_warning(w: str) -> bool:
  return "har inte omvärderats till balansdagskurs" in w


def missing_rate_warning(w: str) -> bool:
  return "saknar valutakurs" in w


async def fx_invoice(session: AsyncSession, s: Seeded, **cols: Any) -> UUID:
  return await customer_invoice(
    session,
    s,
    **{
      "invoice_number": f"F-{uuid4().hex[:6]}",
      "invoice_date": date(2024, 11, 15),
      "currency": "EUR",
      "exchange_rate": 11.2,
      "total": 1000,
      "total_sek": None,
      "vat_amount": 0,
      "vat_amount_sek": None,
      "remaining_amount": 1000,
      **cols,
    },
  )


async def supplier_invoice(session: AsyncSession, s: Seeded, **cols: Any) -> UUID:
  supplier = await scalar(session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Lev AB') RETURNING id", u=s.user_id, c=s.company_id)
  arrival = await scalar(session, "SELECT count(*) + 1 FROM supplier_invoices WHERE company_id = :c", c=s.company_id)
  values: dict[str, Any] = {"status": "approved", "currency": "USD", "exchange_rate": 10.4, "invoice_date": date(2024, 9, 1), "total": 2000, **cols}
  values.setdefault("remaining_amount", values["total"])
  return await scalar(
    session,
    """
      INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency,
                                     exchange_rate, total, remaining_amount)
      VALUES (:u, :c, :s, :a, :n, :invoice_date, :invoice_date, :status, :currency, :exchange_rate, :total, :remaining_amount)
      RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    s=supplier,
    a=arrival,
    n=f"L-{arrival}",
    **values,
  )


async def payment(session: AsyncSession, s: Seeded, invoice_id: UUID, amount: float, payment_date: date) -> None:
  await session.execute(
    text("INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount) VALUES (:u, :c, :i, :d, :a)"),
    {"u": s.user_id, "c": s.company_id, "i": invoice_id, "d": payment_date, "a": amount},
  )


class TestOpenFxItemsAtBalansdagen:
  @pytest.fixture(autouse=True)
  def _clean(self, monkeypatch: pytest.MonkeyPatch) -> None:
    trial_balance(monkeypatch, [], debit=10000, credit=10000)
    unbooked(monkeypatch)

  async def fx_books(self, session: AsyncSession) -> Seeded:
    s = await books(session)
    await posted(session, s, 1)
    await sequence(session, s, "A", 1)
    return s

  async def test_does_not_let_one_interim_revaluation_hide_items_still_open_on_balansdagen(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    await posted(session, s, 2, entry_date=date(2024, 6, 30), source_type="currency_revaluation")
    await session.execute(text("UPDATE voucher_sequences SET last_number = 2 WHERE company_id = :c"), {"c": s.company_id})
    for _ in range(12):
      await fx_invoice(session, s)
    result = await validate(session, s)
    warnings = [w for w in result["warnings"] if revaluation_warning(w)]
    assert len(warnings) == 1
    assert "12 post(er)" in warnings[0]
    assert PERIOD_END in warnings[0]
    assert result["ready"] is True

  async def test_counts_items_with_no_exchange_rate_at_all_and_states_the_different_remedy(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    # The TS's third row carried exchange_rate 0; invoices_exchange_rate_check refuses a 0 rate here, so it is a third
    # row without one (the same unusable-rate state).
    await fx_invoice(session, s, exchange_rate=None)
    await fx_invoice(session, s, exchange_rate=None)
    await fx_invoice(session, s, exchange_rate=None)
    result = await validate(session, s)
    missing = next(w for w in result["warnings"] if missing_rate_warning(w))
    assert "3 post(er)" in missing
    assert "Registrera kursen på fakturan" in missing
    assert not [w for w in result["warnings"] if revaluation_warning(w)]
    assert result["ready"] is True

  async def test_separates_the_two_states_when_both_are_present(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    await fx_invoice(session, s)
    await fx_invoice(session, s)
    await fx_invoice(session, s, exchange_rate=None)
    result = await validate(session, s)
    assert "1 post(er)" in next(w for w in result["warnings"] if missing_rate_warning(w))
    assert "2 post(er)" in next(w for w in result["warnings"] if revaluation_warning(w))

  async def test_still_reports_a_clean_company_as_ready_with_no_fx_warning(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    result = await validate(session, s)
    assert result["ready"] is True
    assert not [w for w in result["warnings"] if "valuta" in w]

  async def test_counts_an_invoice_paid_after_balansdagen(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    invoice = await fx_invoice(
      session, s, status="paid", invoice_date=date(2024, 10, 1), total=5000, paid_amount=5000, remaining_amount=0, paid_at=datetime(2025, 3, 10, tzinfo=UTC)
    )
    await payment(session, s, invoice, 5000, date(2025, 3, 10))
    result = await validate(session, s)
    assert "1 post(er)" in next(w for w in result["warnings"] if revaluation_warning(w))

  async def test_counts_a_partially_paid_fx_invoice(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    invoice = await fx_invoice(session, s, status="partially_paid", total=1000, paid_amount=400, remaining_amount=600)
    await payment(session, s, invoice, 400, date(2024, 12, 1))
    result = await validate(session, s)
    assert "1 post(er)" in next(w for w in result["warnings"] if revaluation_warning(w))

  async def test_ignores_an_invoice_issued_after_balansdagen_even_though_it_is_open_today(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    await fx_invoice(session, s, invoice_date=date(2025, 2, 1))
    assert not [w for w in (await validate(session, s))["warnings"] if "valuta" in w]

  async def test_ignores_sent_eur_quotes_and_proformas(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    await fx_invoice(session, s, document_type="quote")
    await fx_invoice(session, s, document_type="proforma", exchange_rate=None)
    assert not [w for w in (await validate(session, s))["warnings"] if "valuta" in w]

  async def test_counts_open_fx_payables_as_well_as_receivables(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    await supplier_invoice(session, s)
    await supplier_invoice(session, s, status="registered", exchange_rate=None, total=800, invoice_date=date(2024, 9, 2))
    result = await validate(session, s)
    assert "1 post(er)" in next(w for w in result["warnings"] if revaluation_warning(w))
    assert "1 post(er)" in next(w for w in result["warnings"] if missing_rate_warning(w))

  async def test_suppresses_only_the_revaluation_warning_when_a_balansdagen_revaluation_exists(self, session: AsyncSession) -> None:
    s = await self.fx_books(session)
    await posted(session, s, 2, entry_date=date(2024, 12, 31), source_type="currency_revaluation")
    await session.execute(text("UPDATE voucher_sequences SET last_number = 2 WHERE company_id = :c"), {"c": s.company_id})
    await fx_invoice(session, s)
    await fx_invoice(session, s)
    await fx_invoice(session, s, exchange_rate=None)
    result = await validate(session, s)
    assert not [w for w in result["warnings"] if revaluation_warning(w)]
    assert "1 post(er)" in next(w for w in result["warnings"] if missing_rate_warning(w))

  async def test_says_the_check_did_not_run_rather_than_reporting_no_exposure_when_it_fails(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await self.fx_books(session)

    async def failing(*args: Any) -> Any:
      raise RuntimeError("simulated query failure on invoices")

    monkeypatch.setattr(year_end_service, "_rows_or_raise", failing)
    result = await validate(session, s)
    assert any("kunde inte genomföras" in w for w in result["warnings"])
    assert result["ready"] is True


# ── previewYearEndClosing ──────────────────────────────────────────────────────────────────────────────────────────


async def preview(session: AsyncSession, s: Seeded, **kw: Any) -> dict[str, Any]:
  return await year_end_service.preview_year_end_closing(session, s.company_id, s.user_id, str(s.fiscal_period_id), **kw)


def row(account: str, name: str, debit: float, credit: float) -> dict[str, Any]:
  return {"account_number": account, "account_name": name, "account_class": int(account[0]), "closing_debit": debit, "closing_credit": credit}


class TestPreviewYearEndClosing:
  async def test_calculates_net_result_from_class_3_8_accounts(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    trial_balance(
      monkeypatch,
      [row("3001", "Tjänsteintäkter", 0, 500000), row("5010", "Lokalhyra", 200000, 0), row("6570", "Bankavgifter", 150000, 0)],
      debit=350000,
      credit=500000,
    )
    result = await preview(session, s)
    assert result["netResult"] == 150000
    assert (result["closingAccount"], result["closingAccountName"]) == ("2099", "Årets resultat")
    assert len(result["closingLines"]) >= 3
    assert len(result["resultAccountSummary"]) == 3
    line_2099 = next(l for l in result["closingLines"] if l["account_number"] == "2099")
    assert line_2099["debit_amount"] == 0
    assert line_2099["credit_amount"] == result["netResult"]

  async def test_includes_year_end_tagged_depreciation_in_net_result_and_matches_the_2099_line(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await books(session)
    trial_balance(
      monkeypatch,
      [row("3001", "Tjänsteintäkter", 0, 90000), row("5010", "Lokalhyra", 100000, 0), row("7832", "Avskrivningar inventarier", 2000, 0)],
      debit=102000,
      credit=90000,
    )
    result = await preview(session, s)
    assert result["netResult"] == -12000
    line_2099 = next(l for l in result["closingLines"] if l["account_number"] == "2099")
    assert (line_2099["debit_amount"], line_2099["credit_amount"]) == (12000, 0)
    assert result["netResult"] == -line_2099["debit_amount"]

  async def test_uses_2010_for_ef_entity_type(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session, entity_type="enskild_firma")
    trial_balance(monkeypatch, [row("3001", "Intäkter", 0, 100000), row("5010", "Kostnader", 50000, 0)])
    result = await preview(session, s)
    assert (result["closingAccount"], result["closingAccountName"]) == ("2010", "Eget kapital")

  async def test_flags_bolagsskatt_missing_for_ab_profit_year_without_any_89xx_tax_account(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await books(session)
    trial_balance(
      monkeypatch, [row("3001", "Tjänsteintäkter", 0, 500000), row("5010", "Lokalhyra", 200000, 0), row("8811", "Avsättning till periodiseringsfond", 75000, 0)]
    )
    result = await preview(session, s)
    assert result["netResult"] == 225000
    assert result["bolagsskattMissing"] is True

  async def test_does_not_flag_bolagsskatt_missing_when_8910_is_booked(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    trial_balance(monkeypatch, [row("3001", "Tjänsteintäkter", 0, 500000), row("8910", "Skatt på årets resultat", 103000, 0)])
    assert (await preview(session, s))["bolagsskattMissing"] is False

  async def test_does_not_flag_bolagsskatt_missing_for_a_loss_year_or_for_ef(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    trial_balance(monkeypatch, [row("3001", "Tjänsteintäkter", 0, 100000), row("5010", "Lokalhyra", 150000, 0)])
    loss = await preview(session, s)
    assert loss["netResult"] == -50000
    assert loss["bolagsskattMissing"] is False

    ef = await books(session, entity_type="enskild_firma")
    trial_balance(monkeypatch, [row("3001", "Intäkter", 0, 100000)])
    ef_preview = await preview(session, ef)
    assert ef_preview["netResult"] == 100000
    assert ef_preview["bolagsskattMissing"] is False


class TestPreviewDisclosesTheOmforing:
  async def test_discloses_dr_2099_cr_2098_of_this_years_result_for_an_aktiebolag(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    trial_balance(monkeypatch, [row("3001", "Intäkter", 0, 150000)])
    assert (await preview(session, s))["resultAppropriation"] == {
      "from_account": "2099",
      "to_account": "2098",
      "amount": 150000,
      "direction": "profit",
      "entry_date": "2025-01-01",
      "skipped_reason": None,
      "disposed_by": [],
    }

  async def test_discloses_2069_to_2068_for_an_ideell_forening(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session, entity_type="ideell_forening")
    trial_balance(monkeypatch, [row("3001", "Intäkter", 0, 25000)])
    result = await preview(session, s)
    assert result["closingAccount"] == "2069"
    disclosed = result["resultAppropriation"]
    assert (disclosed["from_account"], disclosed["to_account"], disclosed["amount"], disclosed["skipped_reason"]) == ("2069", "2068", 25000, None)

  async def test_counts_a_result_already_closed_by_hand_and_the_balansdagen_revaluation(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session)
    trial_balance(
      monkeypatch,
      [
        row("2099", "Årets resultat", 0, 20000),
        row("3001", "Intäkter", 0, 100000),
        row("5010", "Lokalhyra", 70000, 0),
        row("8999", "Årets resultat", 20000, 0),
      ],
    )

    async def reval(*args: Any) -> dict[str, Any]:
      return {"items": [{"id": "inv-1"}], "lines": [], "closingRates": {}, "totalGain": 1500, "totalLoss": 0, "netEffect": 1500}

    monkeypatch.setattr(revaluation, "preview_currency_revaluation", reval)
    result = await preview(session, s)
    assert result["netResult"] == 10000
    assert result["resultAppropriation"]["amount"] == 31500

  async def test_discloses_the_skip_when_the_next_period_already_disposes_the_result(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await books(session, entity_type="ideell_forening")
    next_id = await insert_year(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", previous_period_id=s.fiscal_period_id)
    await posted(
      session,
      s,
      1172,
      fiscal_period_id=next_id,
      entry_date=date(2025, 5, 1),
      lines=(Line("2067", credit_amount="35059.47"), Line("2069", debit_amount="35059.47")),
    )
    trial_balance(monkeypatch, [row("3001", "Intäkter", 0, 35059.47)])
    assert (await preview(session, s))["resultAppropriation"] == {
      "from_account": "2069",
      "to_account": "2068",
      "amount": 0,
      "direction": "profit",
      "entry_date": "2025-01-01",
      "skipped_reason": "already_disposed",
      "disposed_by": ["A1172"],
    }

  async def test_is_null_for_an_enskild_firma_and_when_the_caller_opts_out(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    ef = await books(session, entity_type="enskild_firma")
    trial_balance(monkeypatch, [row("3001", "Intäkter", 0, 50000)])
    assert (await preview(session, ef))["resultAppropriation"] is None

    ab = await books(session)
    looked_up = Calls([])

    async def spy(*args: Any) -> None:
      looked_up.args.append(args)

    monkeypatch.setattr("api.bookkeeping.result_appropriation.find_next_period", spy)
    assert (await preview(session, ab, result_appropriation=False))["resultAppropriation"] is None
    assert looked_up.args == []
