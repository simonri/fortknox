"""Port of src/lib/vat/__tests__/moved-correction-vat.test.ts: the VAT advice for a rättelse moved out of a locked period. The VAT
difference lands in the correction's momsperiod in the books, but belongs to the original's, and a filed return for it is
corrected instead (SFL 49 kap. 13 §, egen rättelse)."""

from typing import Any

import pytest
from api.bookkeeping import storno_target
from api.bookkeeping.storno_target import StornoTarget
from api.vat import voucher_vat_impact
from api.vat.moved_correction_vat import correction_landing, moved_correction_vat_warning, vat_account_change

ORIGINAL_LINES = [
  {"account_number": "6110", "debit_amount": 800, "credit_amount": 0},
  {"account_number": "2641", "debit_amount": 200, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
]
# The moms was not deductible: all of it is cost.
NO_VAT_LINES = [
  {"account_number": "6110", "debit_amount": 1000, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
]
# Another cost account, the same moms.
SAME_VAT_LINES = [{"account_number": "5410", "debit_amount": 800, "credit_amount": 0}, *ORIGINAL_LINES[1:]]
SESSION: Any = object()


def vat_period(filed_on: str | None) -> dict[str, Any]:
  period = {"type": "quarterly", "year": 2025, "period": 4, "start": "2025-10-01", "end": "2025-12-31", "label": "2025 Q4", "filed_on": filed_on}
  return {"status": "ok", "vat_period": period}


class Preview:
  """preview_voucher_vat_declaration answering what a case sets, as the TS suite mocked it."""

  def __init__(self) -> None:
    self.answer: dict[str, Any] = {}
    self.calls: list[tuple[Any, dict[str, Any]]] = []

  async def __call__(self, session: Any, company_id: Any, **asked: Any) -> dict[str, Any]:
    self.calls.append((company_id, asked))
    return self.answer


@pytest.fixture
def preview(monkeypatch: pytest.MonkeyPatch) -> Preview:
  fake = Preview()
  monkeypatch.setattr(voucher_vat_impact, "preview_voucher_vat_declaration", fake)
  return fake


async def warning(corrected_lines: list[dict[str, Any]]) -> dict[str, Any] | None:
  return await moved_correction_vat_warning(
    SESSION, "company-1", original_date="2025-11-15", correction_date="2026-11-24", original_lines=ORIGINAL_LINES, corrected_lines=corrected_lines
  )


def test_nets_the_corrected_lines_against_the_original_on_every_26xx_account_that_moves() -> None:
  assert vat_account_change(ORIGINAL_LINES, NO_VAT_LINES) == {"2641": -200}
  assert vat_account_change(ORIGINAL_LINES, SAME_VAT_LINES) == {}


@pytest.mark.asyncio
class TestMovedCorrectionVatWarning:
  async def test_names_a_filed_original_period_and_says_to_correct_that_return_instead(self, preview: Preview) -> None:
    preview.answer = vat_period("2026-02-12")
    told = await warning(NO_VAT_LINES)
    assert told is not None
    assert told["code"] == "VAT_OF_MOVED_CORRECTION"
    assert told["message_sv"] == (
      "Rättelsen ändrar momsen. Den bokförs 2026-11-24, så i bokföringen hamnar skillnaden i den momsperioden, men felet hör till 2025 Q4. "
      + "Deklarationen för 2025 Q4 är redan inlämnad (2026-02-12): rätta den i stället, med en egen rättelse hos Skatteverket, och deklarera inte "
      + "skillnaden igen i den senare perioden. Moms i fel period ger skattetillägg (SFL 49 kap. 13 §)."
    )
    assert "The return for 2025 Q4 is already filed (2026-02-12): correct that return instead" in told["message_en"]
    assert told["details"] == {
      "original_entry_date": "2025-11-15",
      "correction_date": "2026-11-24",
      "original_vat_period": "2025 Q4",
      "original_vat_period_filed_on": "2026-02-12",
      "vat_account_change": {"2641": -200},
    }
    ((company_id, asked),) = preview.calls
    assert (company_id, asked["entry_date"]) == ("company-1", "2025-11-15")

  async def test_names_an_original_period_not_filed_here_and_says_the_difference_belongs_there(self, preview: Preview) -> None:
    preview.answer = vat_period(None)
    told = await warning(NO_VAT_LINES)
    assert told is not None
    assert "inte deklarerad här: ta med skillnaden i deklarationen för 2025 Q4" in told["message_sv"]

  async def test_says_nothing_when_the_pair_moves_no_vat_account_or_the_company_files_no_momsdeklaration(self, preview: Preview) -> None:
    assert await warning(SAME_VAT_LINES) is None
    assert preview.calls == []
    preview.answer = {"status": "not_vat_registered", "vat_period": None}
    assert await warning(NO_VAT_LINES) is None

  async def test_names_the_originals_date_when_its_momsperiod_cannot_be_read(self, preview: Preview) -> None:
    preview.answer = {"status": "unavailable", "vat_period": None}
    told = await warning(NO_VAT_LINES)
    assert told is not None
    assert "momsperioden för 2025-11-15" in told["message_sv"]


@pytest.mark.asyncio
async def test_the_landing_asks_the_storno_target_and_judges_vat_only_when_the_pair_moved(preview: Preview, monkeypatch: pytest.MonkeyPatch) -> None:
  original = {
    "id": "orig-1",
    "fiscal_period_id": "fp-2025",
    "entry_date": "2025-11-15",
    "source_type": "manual",
    "lines": [{**line, "debit_amount": str(line["debit_amount"])} for line in ORIGINAL_LINES],
  }
  targets = [StornoTarget("2025-11-15", "fp-2025", moved=False), StornoTarget("2026-11-24", "fp-2026", moved=True)]
  asked: list[Any] = []

  async def target(_session: Any, company_id: Any, entry: Any, date: Any = None, **options: Any) -> StornoTarget:
    asked.append((company_id, entry, date, options))
    return targets[len(asked) - 1]

  monkeypatch.setattr(storno_target, "assert_storno_target", target)
  assert await correction_landing(SESSION, "company-1", original, NO_VAT_LINES) == {
    "target": {"date": "2025-11-15", "fiscal_period_id": "fp-2025", "moved": False},
    "vatWarning": None,
  }
  assert asked == [("company-1", original, None, {"in_first_open_period_when_locked": True})]
  assert preview.calls == []

  preview.answer = vat_period(None)
  moved = await correction_landing(SESSION, "company-1", original, NO_VAT_LINES)
  assert moved["target"]["moved"] is True
  assert moved["vatWarning"]["details"]["correction_date"] == "2026-11-24"
  assert moved["vatWarning"]["details"]["vat_account_change"] == {"2641": -200}
  # A chosen date for the corrected verifikat is the one named.
  targets.append(targets[1])
  chosen = await correction_landing(SESSION, "company-1", original, NO_VAT_LINES, "2026-12-01")
  assert chosen["vatWarning"]["details"]["correction_date"] == "2026-12-01"
