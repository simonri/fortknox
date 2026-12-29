"""Parity of corporate.api.03 (part 2) with Accounted: the K10 computation, the omkostnadsbelopp read from the aktiebok, the ÅRL 5:18 note,
the title of a meeting and the name match between the payroll and the registers. docs/port/tools/parity/record_corporate_api03_owner_tax.py
records the fixtures."""

from typing import Any

from api.corporate.meetings.view import meeting_title
from api.corporate.owner_tax import arl_note, cost_basis, k10_math
from api.corporate.owner_tax.k10_parameters import k10_parameters
from api.corporate.owner_tax.payroll import name_key
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"corporate/owner_tax_{name}.expected.json.gz").cases
  assert cases
  return cases


def test_the_k10_underlag() -> None:
  capped = served = above = 0
  for case in _cases("k10"):
    result: Any = k10_math.compute_k10({**case.args[0], "params": k10_parameters(2026)})
    assert not parity_diff(result, case.result, str(case.args))
    capped += case.result["wage_space"] > 0
    served += case.result["dividend_service"] > 0
    above += case.result["dividend_above_ceiling"] > 0
  assert min(capped, served, above) > 5


def test_the_cost_basis_of_the_register() -> None:
  gaps = set()
  for case in _cases("cost_basis"):
    party_id, held, events, as_of, contributions = case.args
    result = cost_basis.cost_basis_from_register(party_id=party_id, held=held, events=events, as_of=as_of, contributions=contributions)
    assert not parity_diff(result, case.result, str(case.args))
    gaps |= set(case.result["gaps"])
  assert gaps == {"continuity", "price_missing", "renumbered", "untraced"}


def test_the_note_on_loans_to_the_board() -> None:
  for case in _cases("board_note"):
    assert not parity_diff(arl_note.build_board_loans_note(*case.args), case.result, str(case.args))


def test_the_title_of_a_meeting() -> None:
  for case in _cases("title"):
    assert meeting_title(case.args[0]) == case.result


def test_the_name_an_employee_is_matched_by() -> None:
  for case in _cases("name_key"):
    assert name_key(case.args[0]) == case.result


def test_the_vocabulary() -> None:
  (case,) = _cases("vocabulary")
  assert {"gaps": cost_basis.COST_BASIS_GAP_TEXT_SV, "lines": list(k10_math.K10_LINE_KEYS)} == case.result
