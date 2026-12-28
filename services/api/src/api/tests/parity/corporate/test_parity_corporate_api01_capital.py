"""Parity of corporate.api.01 (part 2) with Accounted: docs/port/tools/parity/record_corporate_api01_capital.py records the
fixtures."""

import re
from typing import Any

from api.corporate.beneficial_owners import propose_beneficial_owners
from api.corporate.capital import postings
from api.corporate.capital.dividend_math import split_dividend
from api.corporate.capital.famans import derive_famansforetag
from api.corporate.share_capital_reconciliation import reconcile_with_settings
from api.corporate.tic_seed import lists_representatives, roles_from_tic_snapshot, signatory_rules_from_tic_snapshot
from api.tests.parity.conftest import load_parity, parity_diff


def _snake(name: str) -> str:
  return re.sub(r"[A-Z]", lambda m: f"_{m[0].lower()}", name)


def _check(name: str, answer: Any) -> None:
  cases = load_parity(f"corporate/capital_{name}.expected.json.gz").cases
  assert cases
  for case in cases:
    assert not parity_diff(answer(*case.args), case.result, str(case.args)[:300])


def test_the_split_of_a_dividend() -> None:
  _check("split", split_dividend)


def test_the_famansforetag_derivation() -> None:
  _check("famans", derive_famansforetag)


def test_the_lines_of_the_capital_verifikat() -> None:
  def lines(name: str, args: list[Any]) -> dict[str, Any]:
    built = getattr(postings, _snake(name))(*args)
    return {"built": built, "balanced": postings.lines_balance(built)}

  _check("lines", lines)


def test_the_beneficial_owner_proposal() -> None:
  _check("propose", lambda summary, parties: propose_beneficial_owners(summary, parties, "2026-01-01"))


def test_the_reconciliation_with_the_settings() -> None:
  _check("reconcile", lambda shares, settings: reconcile_with_settings(shares, **settings))


def test_the_roles_and_rules_of_the_registry_snapshot() -> None:
  def snapshot(value: Any) -> dict[str, Any]:
    return {
      "listed": lists_representatives(value),
      "roles": roles_from_tic_snapshot(value),
      "rules": signatory_rules_from_tic_snapshot(value),
    }

  _check("snapshot", snapshot)
