"""Golden parity of the salary.api.08 outputs (recorded by docs/port/tools/parity/record_salary_api08.py): the tax
column a birth year decides and the named column options (their labels are user-visible Swedish)."""

from collections.abc import Callable

from api.salary.tax_column import derive_tax_column, get_tax_column_option
from api.tests.parity.conftest import ParityFixture


def test_derive_tax_column(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/derive_tax_column.expected.json.gz")
  assert sum(1 for case in fixture.cases if case.result == 1) > 100
  assert sum(1 for case in fixture.cases if case.result is None) > 100
  assert_parity(derive_tax_column, fixture)


def test_get_tax_column_option(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(get_tax_column_option, parity_fixture("salary/get_tax_column_option.expected.json.gz"))
