"""src/lib/reconciliation/__tests__/covering-set-candidate.test.ts against api.reconciliation.covering_set_candidate.

The batch set detector (invoicing's detectExplainingVoucherSets, still its stub) is replaced per test as the TS mocked
it; the adapter around it is what is under test."""

from typing import Any

import pytest
from api.invoices import service as invoicing
from api.reconciliation.covering_set_candidate import (
  COVERING_SET_SAME_DATE_CONFIDENCE,
  COVERING_SET_WINDOW_CONFIDENCE,
  covering_set_proposal,
  propose_covering_sets,
)
from api.tests.reconciliation.conftest import Recorder
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPANY = "company-1"
SEK_ACCOUNT = {"ledger_account": "1930", "currency": "SEK"}


def voucher(vid: str, amount: int, on: str, description: str | None = "default") -> dict[str, Any]:
  return {
    "journal_entry_id": vid,
    "voucher_label": vid,
    "voucher_series": vid[0],
    "voucher_number": int(vid[1:]),
    "entry_date": on,
    "description": f"Voucher {vid}" if description == "default" else description,
    "source_type": "invoice_paid",
    "amount": amount,
    "bank_account_number": "1930",
  }


def found_set(vouchers: list[dict[str, Any]], same_date: bool) -> dict[str, Any]:
  return {"vouchers": vouchers, "total": sum(v["amount"] for v in vouchers), "bank_account_number": "1930", "same_date": same_date}


@pytest.fixture
def detect(monkeypatch: pytest.MonkeyPatch) -> Recorder:
  recorder = Recorder({})
  monkeypatch.setattr(invoicing, "detect_explaining_voucher_sets", recorder)
  return recorder


class TestCoveringSetProposal:
  async def test_renders_a_same_date_set_as_strong_as_an_exact_1_1_match_with_every_voucher_listed(self) -> None:
    proposal = covering_set_proposal(
      found_set([voucher("A57", 62500, "2026-07-31", "Inbetalning 063"), voucher("A58", 25750, "2026-07-31", "Inbetalning 064")], True)
    )

    assert proposal == {
      "journal_entry_id": "A57",
      "voucher_number": 57,
      "voucher_series": "A",
      "entry_date": "2026-07-31",
      "description": "Inbetalning 063 + Inbetalning 064",
      "entry_status": "posted",
      "confidence": COVERING_SET_SAME_DATE_CONFIDENCE,
      "reasons": ["exact_sum_same_date"],
      "vouchers": [
        {"journal_entry_id": "A57", "voucher_number": 57, "voucher_series": "A", "entry_date": "2026-07-31", "description": "Inbetalning 063", "amount": 62500},
        {"journal_entry_id": "A58", "voucher_number": 58, "voucher_series": "A", "entry_date": "2026-07-31", "description": "Inbetalning 064", "amount": 25750},
      ],
    }
    assert COVERING_SET_SAME_DATE_CONFIDENCE == 0.95

  async def test_keeps_a_within_window_set_below_the_unattended_auto_apply_floor(self) -> None:
    proposal = covering_set_proposal(found_set([voucher("A3", 1000, "2026-07-28", None)], False))

    assert proposal["confidence"] == COVERING_SET_WINDOW_CONFIDENCE
    assert COVERING_SET_WINDOW_CONFIDENCE < 0.9
    assert proposal["reasons"] == ["exact_sum_within_window"]
    assert proposal["description"] == ""
    assert proposal["vouchers"] == [
      {"journal_entry_id": "A3", "voucher_number": 3, "voucher_series": "A", "entry_date": "2026-07-28", "description": "", "amount": 1000}
    ]


class TestProposeCoveringSets:
  async def test_runs_the_batch_detector_on_the_account_and_maps_every_set_to_a_proposal(self, session: AsyncSession, detect: Recorder) -> None:
    detect.result = {"tx-bg": found_set([voucher("A57", 62500, "2026-07-31"), voucher("A58", 25750, "2026-07-31")], True)}

    proposals = await propose_covering_sets(
      session,
      COMPANY,
      SEK_ACCOUNT,
      [{"id": "tx-bg", "date": "2026-07-31", "amount": 88250, "currency": "SEK"}, {"id": "tx-other", "date": "2026-07-30", "amount": -120, "currency": "SEK"}],
    )

    assert detect.calls == [
      (
        (
          session,
          {
            "companyId": COMPANY,
            "bankAccountNumber": "1930",
            "transactions": [
              {"id": "tx-bg", "date": "2026-07-31", "amount": 88250, "currency": "SEK"},
              {"id": "tx-other", "date": "2026-07-30", "amount": -120, "currency": "SEK"},
            ],
          },
        ),
        {},
      )
    ]
    assert list(proposals) == ["tx-bg"]
    assert proposals["tx-bg"]["journal_entry_id"] == "A57"
    assert proposals["tx-bg"]["confidence"] == 0.95
    assert [v["journal_entry_id"] for v in proposals["tx-bg"]["vouchers"]] == ["A57", "A58"]

  async def test_never_searches_a_non_sek_account(self, session: AsyncSession, detect: Recorder) -> None:
    # The 1:N link compares in the account currency.
    proposals = await propose_covering_sets(
      session, COMPANY, {"ledger_account": "1932", "currency": "EUR"}, [{"id": "tx-eur", "date": "2026-07-31", "amount": 100, "currency": "EUR"}]
    )

    assert proposals == {}
    assert detect.calls == []

  async def test_does_nothing_for_an_empty_row_list(self, session: AsyncSession, detect: Recorder) -> None:
    assert await propose_covering_sets(session, COMPANY, SEK_ACCOUNT, []) == {}
    assert detect.calls == []

  async def test_fails_open_when_the_detector_throws(self, session: AsyncSession, detect: Recorder) -> None:
    # The row stays unmatched, the table stays up.
    detect.result = RuntimeError("db down")

    proposals = await propose_covering_sets(session, COMPANY, SEK_ACCOUNT, [{"id": "tx", "date": "2026-07-31", "amount": 100, "currency": "SEK"}])

    assert proposals == {}
