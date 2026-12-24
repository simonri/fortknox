"""Golden parity of the register refusal sentences (recorded by docs/port/tools/parity/record_salary_register_locks.py)."""

from collections.abc import Callable

import pytest
from api.salary.register_locks import register_refusal_message_sv
from api.tax import service as tax_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.parity.conftest import ParityFixture
from api.tests.salary.owner_fakes import is_swedish_holiday_iso


def test_register_refusal_message(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None], monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, tax_service, "is_swedish_holiday_iso", is_swedish_holiday_iso)
  fixture = parity_fixture("salary/register_refusal_message.expected.json.gz")
  assert len({case.result for case in fixture.cases}) > 200
  assert_parity(register_refusal_message_sv, fixture)
