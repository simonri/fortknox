"""Port of the server cases of src/lib/company/__tests__/tab-guard.test.ts (describe shouldRefuseForTabCompany, 5 cases):
api.companies.tab_guard. The browser cases are apps/web/src/lib/company/tab-guard.test.ts."""

from api.companies.tab_guard import ACTIVE_COMPANY_HEADER, COMPANY_SWITCH_PATH, TAB_COMPANY_HEADER, should_refuse_for_tab_company

BASE = {"method": "POST", "pathname": "/invoices", "tab_company_header": "company-2", "active_company_id": "company-1"}


def refuse(**overrides: object) -> bool:
  return should_refuse_for_tab_company(**{**BASE, **overrides})  # type: ignore[arg-type]


class TestShouldRefuseForTabCompany:
  def test_refuses_a_write_naming_another_company_than_the_active_one(self) -> None:
    for method in ("POST", "PUT", "PATCH", "DELETE", "post"):
      assert refuse(method=method) is True

  def test_allows_a_write_naming_the_active_company(self) -> None:
    assert refuse(tab_company_header="company-1") is False

  def test_allows_a_write_without_the_header(self) -> None:
    assert refuse(tab_company_header=None) is False
    assert refuse(tab_company_header="  ") is False

  def test_never_refuses_reads(self) -> None:
    for method in ("GET", "HEAD", "OPTIONS"):
      assert refuse(method=method) is False
    assert refuse(method=None) is False

  def test_never_refuses_the_company_switch(self) -> None:
    assert refuse(pathname=COMPANY_SWITCH_PATH) is False


def test_header_names_are_the_wire_identifiers() -> None:
  assert TAB_COMPANY_HEADER == "x-tab-company-id"
  assert ACTIVE_COMPANY_HEADER == "x-active-company-id"
