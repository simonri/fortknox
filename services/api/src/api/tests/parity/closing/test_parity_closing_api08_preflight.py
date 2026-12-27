"""Golden parity of the iXBRL preflight (recorded by docs/port/tools/parity/record_closing_api08_preflight.py): K2 and K3 inputs that
keep and break its rules, every issue and message."""

from collections.abc import Callable
from typing import Any

import pytest
from api.annual_report.ixbrl.validate.rules import run_preflight_checks


@pytest.mark.parametrize("framework", ["k2", "k3"])
def test_the_preflight(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any], framework: str) -> None:
  assert_parity(run_preflight_checks, parity_fixture(f"closing/preflight_{framework}.expected.json.gz"))
