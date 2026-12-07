"""platform.api.06 against Node (fixtures from docs/port/tools/parity/record_platform_utils.py): the rest of money.ts
and utils.ts, the PDF number guard, XML escaping, PII redaction and the UUID / org-number display shapes."""

from decimal import Decimal
from typing import Any

import pytest
from api.common.format import (
  format_amount,
  format_date_long,
  format_date_time,
  format_kronor,
  format_org_number,
  format_row_amount,
  format_whole_kr,
  swedish_today,
  utc_date_stamp,
)
from api.common.invariants.org_number import format_org_number_display
from api.common.invariants.uuid import is_uuid
from api.common.observability.redact import redact_string
from api.common.pdf.number_text import format_date_sv, pdf_amount, pdf_number_text
from api.common.utils import is_valid_exchange_rate, to_single_line
from api.common.xml import escape_xml
from api.currency import currency_utils
from api.money import (
  equal_ore,
  format_amount_input,
  infer_decimal_mark,
  is_zero_ore,
  multiply_ore,
  parse_amount_input,
  parse_amount_term,
  parse_decimal_input,
  parse_swedish_amount,
  round_to_whole_kronor,
  sum_ore,
  truncate_to_whole_kronor,
  whole_krona_percentage,
)

CASES: list[tuple[str, Any]] = [
  ("truncate_to_whole_kronor", truncate_to_whole_kronor),
  ("is_zero_ore", is_zero_ore),
  ("equal_ore", equal_ore),
  ("sum_ore", sum_ore),
  ("format_amount", format_amount),
  ("format_whole_kr", format_whole_kr),
  ("format_date_time", format_date_time),
  ("format_date_long", format_date_long),
  ("swedish_today", swedish_today),
  ("utc_date_stamp", utc_date_stamp),
  ("format_org_number", format_org_number),
  ("format_org_number_display", format_org_number_display),
  ("is_valid_exchange_rate", is_valid_exchange_rate),
  ("pdf_number_text", pdf_number_text),
  ("pdf_amount", pdf_amount),
  ("escape_xml", escape_xml),
  ("redact_string", redact_string),
  ("is_uuid", is_uuid),
  # Recorded at f55bc8614 (platform.delta.07).
  ("multiply_ore", multiply_ore),
  ("round_to_whole_kronor", round_to_whole_kronor),
  ("whole_krona_percentage", whole_krona_percentage),
  ("parse_decimal_input", parse_decimal_input),
  ("parse_swedish_amount", parse_swedish_amount),
  ("infer_decimal_mark", infer_decimal_mark),
  ("parse_amount_input", parse_amount_input),
  ("parse_amount_term", parse_amount_term),
  ("format_amount_input", format_amount_input),
  ("format_kronor", format_kronor),
  ("format_row_amount", format_row_amount),
  ("to_single_line", to_single_line),
]


@pytest.fixture(autouse=True)
def ledger_currency_rule(monkeypatch: pytest.MonkeyPatch) -> None:
  """isLedgerCurrency (src/lib/bookkeeping/currency-utils.ts at f55bc8614, `!currency || currency === 'SEK'`) is
  ledger's, a PortStub until ledger reaches the pin; format_row_amount's parity runs on the pin's rule."""
  monkeypatch.setattr(currency_utils, "is_ledger_currency", lambda currency: not currency or currency == "SEK")


@pytest.mark.parametrize(("name", "fn"), CASES, ids=[name for name, _ in CASES])
def test_matches_node(name: str, fn: Any, parity_fixture, assert_parity) -> None:
  assert_parity(fn, parity_fixture(f"platform/{name}.expected.json.gz"))


def test_sum_ore_adds_in_doubles_left_to_right() -> None:
  # 0.1 + 0.2 is 0.30000000000000004 in doubles; one roundOre on the total gives 0.3.
  assert sum_ore([Decimal("0.1"), Decimal("0.2")]) == Decimal("0.3")


@pytest.mark.parametrize("name", ["format_date_sv", "format_date_sv_legacy"])
def test_format_date_sv_matches_node(name: str, parity_fixture) -> None:
  """`new Date(iso)` is V8's whole date parser (the ES5 format and the legacy grammar), so every recorded input, the
  seeded ISO-shaped corpus and the legacy one (slash dates, month and day names, AM/PM, zone names, offsets), gives
  Node's answer."""
  fixture = parity_fixture(f"platform/{name}.expected.json.gz")
  mismatches = [
    f"{case.args[0]!r}: expected {case.result!r}, got {format_date_sv(case.args[0])!r}" for case in fixture.cases if format_date_sv(case.args[0]) != case.result
  ]
  assert mismatches == []
