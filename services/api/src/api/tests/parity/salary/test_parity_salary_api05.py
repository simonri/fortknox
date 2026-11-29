"""Golden parity of the salary.api.05 outputs (recorded by docs/port/tools/parity/record_salary_api05.py): medelantal
anställda, the FTE average the årsredovisning note and the iXBRL fact disclose, and the override resolver."""

from collections.abc import Callable

from api.salary.medelantal import compute_medelantal_anstallda, resolve_medelantal_anstallda
from api.tests.parity.conftest import ParityFixture


def test_compute_medelantal(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(compute_medelantal_anstallda, parity_fixture("salary/compute_medelantal.expected.json.gz"))


def test_resolve_medelantal(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(resolve_medelantal_anstallda, parity_fixture("salary/resolve_medelantal.expected.json.gz"))
