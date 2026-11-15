"""platform.api.06 against Node (fixtures from docs/port/tools/parity/record_platform_utils.py): the rest of money.ts
and utils.ts, the PDF number guard, XML escaping, PII redaction and the UUID / org-number display shapes."""

from decimal import Decimal
from typing import Any

import pytest
from api.common.format import format_amount, format_date_long, format_date_time, format_org_number, format_whole_kr, swedish_today, utc_date_stamp
from api.common.invariants.org_number import format_org_number_display
from api.common.invariants.uuid import is_uuid
from api.common.observability.redact import redact_string
from api.common.pdf import number_text
from api.common.pdf.number_text import format_date_sv, pdf_amount, pdf_number_text
from api.common.utils import is_valid_exchange_rate
from api.common.xml import escape_xml
from api.money import equal_ore, is_zero_ore, sum_ore, truncate_to_whole_kronor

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
]


@pytest.mark.parametrize(("name", "fn"), CASES, ids=[name for name, _ in CASES])
def test_matches_node(name: str, fn: Any, parity_fixture, assert_parity) -> None:
  assert_parity(fn, parity_fixture(f"platform/{name}.expected.json.gz"))


def test_sum_ore_adds_in_doubles_left_to_right() -> None:
  # 0.1 + 0.2 is 0.30000000000000004 in doubles; one roundOre on the total gives 0.3.
  assert sum_ore([Decimal("0.1"), Decimal("0.2")]) == Decimal("0.3")


def test_format_date_sv_matches_node_on_the_ported_grammar(parity_fixture) -> None:
  """`new Date(iso)` is ported for the ECMAScript format and the numeric Y-M-D forms of V8's legacy parser (what the
  report templates pass: stored dates, toISOString(), Postgres text timestamps). The rest of the legacy grammar
  ('2' is 2001-02-01, '879' is year 879, '2026-001') is not (FOLLOWUPS): those inputs read as Invalid Date here, and
  the number of them Node does read as a date is pinned so the gap cannot grow unnoticed."""
  fixture = parity_fixture("platform/format_date_sv.expected.json.gz")
  mismatches: list[str] = []
  gap = 0
  for case in fixture.cases:
    (value,) = case.args
    got = format_date_sv(value)
    if value and not (number_text._JS_DATE.fullmatch(value) or number_text._LEGACY_DATE.fullmatch(value)):
      gap += case.result != "Invalid Date"
      if got != "Invalid Date":
        mismatches.append(f"{value!r}: outside the ported grammar but parsed as {got!r}")
      continue
    if got != case.result:
      mismatches.append(f"{value!r}: expected {case.result!r}, got {got!r}")
  assert mismatches == []
  # 101 seeded, plus four appended: two full-width / Arabic-Indic years (V8's legacy parser skips them and reads
  # 2001-01-01), a trailing U+001C, which it skips, and "2026\n", a bare year.
  assert gap == 105
