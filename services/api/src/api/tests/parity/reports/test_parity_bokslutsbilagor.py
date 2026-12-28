"""The bokslutsbilagor and the words of their PDF against Node (docs/port/tools/parity/record_reports_bokslutsbilagor.py). The words
are compared without their order: react-pdf and WeasyPrint write the same text in another order and break lines elsewhere."""

from collections import Counter
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pypdfium2
import pytest
from api.common.composition.closing_reconciliation import CLOSING_RECONCILIATION
from api.reconciliation import accounts, attachments_store, manual_reconciliation, signoff_store
from api.reconciliation.manual_reconciliation import BalanceSheetSnapshot
from api.reports import bokslutsbilagor as bilagor

HYPHEN = "\ufffe"
"""What pypdfium2 reads where react-pdf hyphenated a word at the end of a line."""


def by_key(rows: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
  return {row[key]: row for row in rows}


def answer(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, value: Any) -> None:
  """A read that answers `value`; None is a read that failed."""
  monkeypatch.setattr(module, name, AsyncMock(return_value=value) if value is not None else AsyncMock(side_effect=RuntimeError(f"{name} down")))


async def generate(year: Mapping[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any] | None:
  """generate_bokslutsbilagor with every read answered by the year's rows."""
  monkeypatch.setattr(bilagor.ReportRepository, "fiscal_period", AsyncMock(return_value=year["period"]))
  monkeypatch.setattr(bilagor, "select_one", AsyncMock(return_value=year["company"]))
  balances = year["balances"]
  snapshot = None if balances is None else BalanceSheetSnapshot(period={}, as_of="2026-12-31", rows=by_key(balances, "account_number"))
  answer(monkeypatch, manual_reconciliation, "load_balance_sheet_snapshot", snapshot)
  answer(monkeypatch, accounts, "list_reconciliation_accounts", year["accounts"])
  answer(monkeypatch, bilagor, "_signoffs_on", None if year["on_day"] is None else by_key(year["on_day"], "account_key"))
  answer(monkeypatch, signoff_store, "get_latest_signoffs", None if year["latest"] is None else by_key(year["latest"], "account_key"))
  answer(monkeypatch, attachments_store, "list_attachment_rows_in_range", year["attachments"])

  async def checklist(*_args: Any, accounts: Any, **_options: Any) -> Any:
    await accounts
    return year["checklist"]

  monkeypatch.setattr(bilagor.closing, "build_bokslut_checklist", checklist)

  async def specifications(_session: Any, _company_id: Any, _snapshot: Any, only: set[str]) -> dict[str, dict[str, Any]]:
    assert only <= set(CLOSING_RECONCILIATION.specification_providers)
    return by_key([row for row in year["specifications"] if row["account_number"] in only], "account_number")

  async def labels(ids: list[str]) -> dict[str, str]:
    if year["labels"] is None:
      raise RuntimeError("labels down")
    return {id_: year["labels"][id_] for id_ in ids if id_ in year["labels"]}

  monkeypatch.setattr(manual_reconciliation, "load_specification_amounts", specifications)
  made = await bilagor.generate_bokslutsbilagor(
    MagicMock(), "company-1", "period-1", user_id="user-1", resolve_user_labels=labels, app_version=year["app_version"]
  )
  return made and {**made, "generated_at": year["generated_at"]}


@pytest.mark.asyncio
async def test_the_report_of_every_year(parity_fixture: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  for number, case in enumerate(parity_fixture("reports/bokslutsbilagor_reports.expected.json.gz").cases):
    assert await generate(case.args[0], monkeypatch) == case.result, number


def words(pages: list[list[str]]) -> Counter[str]:
  """The words of every page; pypdfium2 runs react-pdf's "tillämpl." into the cell after it."""
  return Counter(" ".join(word for page in pages for word in page).replace(HYPHEN, "").replace("tillämpl.", "tillämpl. ").split())


@pytest.mark.asyncio
@pytest.mark.parametrize("index", range(12))
async def test_the_pdf_prints_the_same_words(parity_fixture: Any, index: int) -> None:
  case = parity_fixture("reports/bokslutsbilagor_pdf.expected.json.gz").cases[index]
  document = pypdfium2.PdfDocument(await bilagor.render_bokslutsbilagor_pdf(case.args[0]))
  ours = [page.get_textpage().get_text_range().split() for page in document]
  if len(ours) == len(case.result):
    assert words(ours) == words(case.result)
    return
  # The pages break elsewhere: what repeats on each (header, footer) is compared once, and the rows by their first words.
  numbers = {str(n) for n in range(10)}
  assert set(words(ours)) - numbers == set(words(case.result)) - numbers
  for start in ("Ingående", "Underlag:", "sha256", "Borttagen:", "Klart", "Öppet", "[-]"):
    assert words(ours)[start] == words(case.result)[start], start
