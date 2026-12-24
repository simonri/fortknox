"""Port of src/lib/vat/__tests__/voucher-filed-period-warning.test.ts: the booking-time warning for a verifikat that changes
a filed momsdeklaration, over the two things it reads: which filed period a date lies in, and what the declaration would read
of the lines. Both are stubbed here, as in the TS, the effect by a stand-in that answers from the lines it is handed (input
moms on 2641 is ruta 48), so a posting judged on the wrong lines or the wrong date fails a test. The real chain is
test_filed_period_chain.py."""

from collections.abc import Mapping, Sequence
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from api.vat import voucher_filed_period_warning as module
from api.vat.filed_period_for_date import FiledVatPeriod
from api.vat.voucher_filed_period_warning import describe_filed_periods, filed_period_voucher_warning

pytestmark = pytest.mark.asyncio

SESSION: Any = Mock()
Q1: FiledVatPeriod = {"tax_period": "2026-Q1", "period_start": "2026-01-01", "period_end": "2026-03-31", "filed_on": "2026-05-12"}
Q2: FiledVatPeriod = {"tax_period": "2026-Q2", "period_start": "2026-04-01", "period_end": "2026-06-30", "filed_on": "2026-08-17"}
Q3: FiledVatPeriod = {"tax_period": "2026-Q3", "period_start": "2026-07-01", "period_end": "2026-09-30", "filed_on": "2026-11-11"}


def line(account: str, debit: float = 0, credit: float = 0) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


def purchase(vat: int, cost: str = "6540") -> list[dict[str, Any]]:
  return [line(cost, debit=vat * 4), line("2641", debit=vat), line("1930", credit=vat * 5)]


BANK_FEE = [line("6570", debit=45), line("1930", credit=45)]
ORIGINAL = {"entry_date": "2026-09-27", "lines": purchase(100)}


def answer(**over: Any) -> dict[str, Any]:
  return {"status": "ok", "vat_period": None, "counted": True, "excluded_as": None, "rutor_change": {}, "summary": "", **over}


class Seams:
  """The filing record and the declaration's reading, as each case sets them."""

  def __init__(self) -> None:
    self.filed_on: dict[str, FiledVatPeriod] = {}
    self.filed = AsyncMock(side_effect=self._filed)
    self.impact = AsyncMock(side_effect=self._reads_input_vat)

  async def _filed(self, _session: Any, _company: Any, dates: Sequence[str]) -> dict[str, FiledVatPeriod]:
    return {date: self.filed_on[date] for date in dates if date in self.filed_on}

  async def _reads_input_vat(self, _session: Any, _company: Any, *, lines: Sequence[Mapping[str, Any]], **_: Any) -> dict[str, Any]:
    vat = sum(row["debit_amount"] - row["credit_amount"] for row in lines if row["account_number"] == "2641")
    return answer(rutor_change={"ruta48": vat, "ruta49": -vat} if vat else {})

  def answers(self, *answers: dict[str, Any]) -> None:
    self.impact.side_effect = list(answers)

  @property
  def readings(self) -> list[dict[str, Any]]:
    """The (date, lines) of every reading the warning asked for, in order."""
    return [{"date": call.kwargs["entry_date"], "lines": call.kwargs["lines"]} for call in self.impact.await_args_list]


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  seams = Seams()
  monkeypatch.setattr(module, "filed_vat_periods_of_dates", seams.filed)
  monkeypatch.setattr(module, "preview_voucher_vat_declaration", seams.impact)
  return seams


async def warn(entry_date: str, lines: Sequence[Mapping[str, Any]], *args: Any, filed: Any = None, **fields: Any) -> Any:
  voucher: Any = {"entry_date": entry_date, "lines": lines, **fields}
  return await filed_period_voucher_warning(SESSION, "c-1", voucher, *args, filed=filed)


class TestANewVerifikat:
  async def test_warns_when_it_moves_a_ruta_of_a_filed_period_naming_the_period_and_its_filing_date(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-27": Q3}
    assert await warn("2026-09-27", purchase(125)) == {
      "code": "VAT_PERIOD_ALREADY_FILED",
      "message_sv": "Verifikationen ändrar underlaget för en momsdeklaration som redan är inlämnad: 2026-Q3 (inlämnad 2026-11-11). "
      + "Bokförs den här kan deklarationen behöva rättas. "
      + "Hör affärshändelsen till en senare period, välj ett datum där i stället.",
      "message_en": "The voucher changes the figures behind a VAT return already filed: 2026-Q3 (filed 2026-11-11). "
      + "If it is booked here, the return may need correcting. "
      + "If the business event belongs to a later period, pick a date there instead.",
      "details": {"entry_date": "2026-09-27", "filed_periods": [{**Q3, "rutor_change": {"ruta48": 125, "ruta49": -125}}]},
    }
    seams.impact.assert_awaited_once_with(SESSION, "c-1", entry_date="2026-09-27", lines=purchase(125), is_opening_balance=False)

  async def test_speaks_of_a_booking_with_no_date_to_pick(self, seams: Seams) -> None:
    """For a samlingsverifikat or an underlag booked from Inkorgen."""
    seams.filed_on = {"2026-09-27": Q3}
    warning = await warn("2026-09-27", purchase(125), "booking")
    assert warning["message_sv"] == (
      "Bokningen ändrar underlaget för en momsdeklaration som redan är inlämnad: 2026-Q3 (inlämnad 2026-11-11). "
      + "Görs bokningen kan deklarationen behöva rättas."
    )
    assert warning["message_en"] == (
      "The booking changes the figures behind a VAT return already filed: 2026-Q3 (filed 2026-11-11). If it is made, the return may need correcting."
    )

  async def test_speaks_of_the_row_for_a_bank_row(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-27": Q3}
    warning = await warn("2026-09-27", purchase(125), "bank_row")
    assert warning["message_sv"] == (
      "Bokningen ändrar underlaget för en momsdeklaration som redan är inlämnad: 2026-Q3 (inlämnad 2026-11-11). "
      + "Bokförs raden kan deklarationen behöva rättas."
    )
    assert warning["message_en"] == (
      "The booking changes the figures behind a VAT return already filed: 2026-Q3 (filed 2026-11-11). "
      + "If the row is booked, the return may need correcting."
    )

  async def test_reads_no_filing_record_when_the_caller_hands_it_in(self, seams: Seams) -> None:
    """A period no posting lies in moves nothing."""
    handed = {"2026-09-27": Q3, "2026-05-02": Q2}
    warning = await warn("2026-09-27", purchase(125), filed=handed)
    seams.filed.assert_not_awaited()
    assert warning["details"] == {"entry_date": "2026-09-27", "filed_periods": [{**Q3, "rutor_change": {"ruta48": 125, "ruta49": -125}}]}
    assert await warn("2026-10-20", purchase(125), filed=handed) is None
    assert await warn("2026-09-27", purchase(125), filed={}) is None
    seams.filed.assert_not_awaited()
    assert seams.impact.await_count == 1

  async def test_says_nothing_and_reads_no_more_when_the_date_lies_in_no_filed_period(self, seams: Seams) -> None:
    assert await warn("2026-10-20", purchase(125)) is None
    seams.impact.assert_not_awaited()

  async def test_says_nothing_about_a_bank_fee(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-27": Q3}
    assert await warn("2026-09-27", BANK_FEE) is None

  async def test_warns_when_only_a_base_ruta_moves(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-27": Q3}
    seams.answers(answer(rutor_change={"ruta05": 20000}))
    warning = await warn("2026-09-27", [line("1790", debit=20000), line("3001", credit=20000)])
    assert warning["details"]["filed_periods"] == [{**Q3, "rutor_change": {"ruta05": 20000}}]
    # It says the declaration changes, never "the moms".
    assert "momsen" not in warning["message_sv"]

  async def test_says_nothing_about_a_verifikat_left_out_or_a_company_that_files_none(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-27": Q3}
    moves = {"rutor_change": {"ruta48": 125}}
    seams.answers(answer(counted=False, excluded_as="net_account_shape", **moves), answer(status="not_vat_registered", counted=None, **moves))
    assert await warn("2026-09-27", purchase(125)) is None
    assert await warn("2026-09-27", purchase(125)) is None

  async def test_reads_the_rattelse_of_an_ingaende_balans_by_the_opening_balance_rule(self, seams: Seams) -> None:
    """And says nothing while that rule has not counted it."""
    seams.filed_on = {"2026-07-01": Q3}
    undecided = answer(counted=None, rutor_change={"ruta48": 300})
    seams.answers(undecided, answer(counted=False, excluded_as="opening_balance"))
    balances = [line("2641", debit=300), line("2099", credit=300)]
    replaces = {"entry_date": "2026-07-01", "lines": balances}
    assert await warn("2026-07-01", balances, replaces=replaces, opening_balance=True) is None
    assert [call.kwargs["is_opening_balance"] for call in seams.impact.await_args_list] == [True, True]

  async def test_asks_nothing_of_a_date_that_is_no_date(self, seams: Seams) -> None:
    assert await warn("", purchase(125)) is None
    seams.filed.assert_not_awaited()

  async def test_raises_when_the_effect_cannot_be_read(self, seams: Seams) -> None:
    """So the guard never reads a failure as "no warning"."""
    seams.filed_on = {"2026-09-27": Q3}
    seams.answers(answer(status="unavailable", counted=None))
    with pytest.raises(RuntimeError, match="voucher VAT impact unavailable"):
      await warn("2026-09-27", purchase(125))


class TestARattelseJudgedAsThePairItPosts:
  async def test_reads_the_new_lines_on_its_date_and_the_originals_on_the_originals(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-27": Q3, "2026-06-30": Q2}
    await warn("2026-06-30", purchase(125), replaces=ORIGINAL)
    assert seams.readings == [{"date": "2026-06-30", "lines": purchase(125)}, {"date": "2026-09-27", "lines": purchase(100)}]

  async def test_says_nothing_when_it_leaves_the_moms_as_it_was(self, seams: Seams) -> None:
    """Another cost account."""
    seams.filed_on = {"2026-09-27": Q3}
    assert await warn("2026-09-27", purchase(100, "5410"), replaces=ORIGINAL) is None
    assert len(seams.readings) == 2

  async def test_warns_with_the_net_change(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-27": Q3}
    warning = await warn("2026-09-27", purchase(125), replaces=ORIGINAL)
    assert warning["message_sv"] == (
      "Rättelsen ändrar underlaget för en momsdeklaration som redan är inlämnad: 2026-Q3 (inlämnad 2026-11-11). "
      + "Görs rättelsen kan deklarationen behöva rättas."
    )
    assert warning["message_en"] == (
      "The correction changes the figures behind a VAT return already filed: 2026-Q3 (filed 2026-11-11). If it is made, the return may need correcting."
    )
    # 125 in, the original's 100 out.
    assert warning["details"]["filed_periods"] == [{**Q3, "rutor_change": {"ruta48": 25, "ruta49": -25}}]

  async def test_warns_about_the_storno_alone_when_dated_in_an_open_period(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-27": Q3}
    warning = await warn("2026-11-17", purchase(125), replaces=ORIGINAL)
    # Only the original's date is filed: its 100 leaves that period, and the new 125 is not read at all.
    assert seams.readings == [{"date": "2026-09-27", "lines": purchase(100)}]
    assert warning["details"]["filed_periods"] == [{**Q3, "rutor_change": {"ruta48": -100, "ruta49": 100}}]

  async def test_warns_about_the_new_lines_alone_when_corrected_into_a_filed_period(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-30": Q3}
    warning = await warn("2026-09-30", purchase(125), replaces={"entry_date": "2026-10-05", "lines": purchase(100)})
    assert seams.readings == [{"date": "2026-09-30", "lines": purchase(125)}]
    assert warning["details"]["filed_periods"] == [{**Q3, "rutor_change": {"ruta48": 125, "ruta49": -125}}]

  async def test_names_both_periods_when_it_moves_moms_from_one_into_another(self, seams: Seams) -> None:
    seams.filed_on = {"2026-09-27": Q3, "2026-06-30": Q2}
    warning = await warn("2026-06-30", purchase(125), replaces=ORIGINAL)
    assert warning["message_sv"] == (
      "Rättelsen ändrar underlaget för momsdeklarationer som redan är inlämnade: "
      + "2026-Q2 (inlämnad 2026-08-17) och 2026-Q3 (inlämnad 2026-11-11). Görs rättelsen kan deklarationerna behöva rättas."
    )
    assert warning["message_en"] == (
      "The correction changes the figures behind VAT returns already filed: 2026-Q2 (filed 2026-08-17) and 2026-Q3 (filed 2026-11-11). "
      + "If it is made, the returns may need correcting."
    )
    assert warning["details"]["filed_periods"] == [
      {**Q2, "rutor_change": {"ruta48": 125, "ruta49": -125}},
      {**Q3, "rutor_change": {"ruta48": -100, "ruta49": 100}},
    ]


async def test_describe_filed_periods_joins_three_with_commas_and_a_last_word() -> None:
  assert describe_filed_periods([Q1, Q2, Q3], "sv") == "2026-Q1 (inlämnad 2026-05-12), 2026-Q2 (inlämnad 2026-08-17) och 2026-Q3 (inlämnad 2026-11-11)"
  assert describe_filed_periods([Q1], "en") == "2026-Q1 (filed 2026-05-12)"
