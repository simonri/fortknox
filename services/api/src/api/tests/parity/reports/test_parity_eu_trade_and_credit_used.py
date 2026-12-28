"""The EU trade a momsdeklaration shows and the credit a kreditfaktura used, against Node
(docs/port/tools/parity/record_reports_api12.py)."""

from decimal import Decimal
from typing import Any

from api.reports.credit_note_settlement import credit_note_credit_used, outstanding_with_credit_used
from api.reports.eu_trade import eu_trade_in_rutor, format_eu_trade_boxes, has_eu_trade


def eu_trade(rutor: dict[str, Any]) -> dict[str, Any]:
  rutor = {ruta: Decimal(str(value)) for ruta, value in rutor.items()}
  found = eu_trade_in_rutor(rutor)
  return {"found": found, "has": has_eu_trade(rutor), "text": format_eu_trade_boxes(found)}


def credit_used(rows: list[dict[str, Any]], as_of_date: str | None = None) -> dict[str, Any]:
  used = credit_note_credit_used(rows, as_of_date)
  return {
    "used": [list(item) for item in used.items()],
    "outstanding": [outstanding_with_credit_used(Decimal(str(r["total"])), used.get(r["id"])) for r in rows],
  }


def test_the_eu_trade_of_a_declaration(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(eu_trade, parity_fixture("reports/eu_trade.expected.json.gz"))


def test_the_credit_used_and_what_stays_open(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(credit_used, parity_fixture("reports/credit_used.expected.json.gz"), signed_zero=False)
