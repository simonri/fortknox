"""Port of src/lib/bookkeeping/account-roles/__tests__/account-roles.test.ts (12 cases) and partial-pack.test.ts
(3 cases) against api.accounts.account_roles. partial-pack's vi.mock of se-bas is a monkeypatch of the SE pack."""

from types import MappingProxyType
from typing import Any

import pytest
from api.accounts.account_roles import (
  ACCOUNT_ROLES,
  PINNED_JURISDICTION,
  AccountRole,
  AccountRoleError,
  AccountRoleScope,
  is_account_role,
  resolve_account_role,
  se_bas,
)
from api.accounts.account_roles.se_bas import SE_BAS_ACCOUNT_ROLES
from api.accounts.bas_data import BAS_REFERENCE
from api.accounts.bas_reference import BAS_ACCOUNT_NUMBERS

SE = AccountRoleScope(jurisdiction="SE")

# The SE pack, spelled out. Each value is the literal the call sites wrote before they asked for the role, with the BAS
# 2026 name it carries in api.accounts.bas_data. Changing one changes bookings: it needs its own decision, never a
# drive-by edit.
SE_EXPECTED: dict[str, tuple[str, str]] = {
  "bank": ("1930", "Företagskonto"),
  "accounts_receivable": ("1510", "Kundfordringar"),
  "accounts_payable": ("2440", "Leverantörsskulder"),
  "output_vat_25": ("2611", "Utgående moms på försäljning inom Sverige, 25 %"),
  "output_vat_12": ("2621", "Utgående moms på försäljning inom Sverige, 12 %"),
  "output_vat_6": ("2631", "Utgående moms på försäljning inom Sverige, 6 %"),
  "input_vat": ("2641", "Debiterad ingående moms"),
  "vat_settlement": ("2650", "Redovisningskonto för moms"),
  "vat_receivable": ("1650", "Momsfordran"),
  "rounding": ("3740", "Öres- och kronutjämning"),
  "customer_advances": ("2420", "Förskott från kunder"),
  "payment_fees": ("6570", "Bankkostnader"),
  "operating_fx_gain": ("3960", "Valutakursvinster på fordringar och skulder av rörelsekaraktär"),
  "operating_fx_loss": ("7960", "Valutakursförluster på fordringar och skulder av rörelsekaraktär"),
  "input_vat_reverse_charge_foreign": ("2645", "Beräknad ingående moms på förvärv från utlandet"),
  "input_vat_reverse_charge_domestic": ("2647", "Ingående moms omvänd betalningsskyldighet varor och tjänster i Sverige"),
  "rot_rut_receivable": ("1513", "Kundfordringar: delad faktura"),
  "oss_sales": ("3106", "Försäljning varor till annat EU-land, momspliktig"),
  "oss_output_vat": ("2670", "Utgående moms på försäljning inom EU, OSS"),
  "export_goods_sales": ("3105", "Försäljning varor till land utanför EU"),
  "foreign_per_diem_tax_free": ("7323", "Skattefria traktamenten, utlandet"),
  "foreign_per_diem_taxable": ("7324", "Skattepliktiga traktamenten, utlandet"),
  "late_payment_interest_income": ("8313", "Ränteintäkter från kortfristiga fordringar"),
}


def caught(scope: AccountRoleScope, role: Any) -> AccountRoleError:
  with pytest.raises(AccountRoleError) as info:
    resolve_account_role(scope, role)
  return info.value


class TestSePack:
  def test_answers_every_role_and_only_the_roles(self) -> None:
    assert sorted(SE_BAS_ACCOUNT_ROLES) == sorted(ACCOUNT_ROLES)

  @pytest.mark.parametrize("role", ACCOUNT_ROLES)
  def test_resolves_to_its_pinned_bas_account(self, role: AccountRole) -> None:
    assert resolve_account_role(SE, role) == SE_EXPECTED[role][0]

  @pytest.mark.parametrize("role", ACCOUNT_ROLES)
  def test_is_a_bas_2026_account_with_the_expected_name(self, role: AccountRole) -> None:
    account, name = SE_EXPECTED[role]
    assert account in BAS_ACCOUNT_NUMBERS
    assert next((a["account_name"] for a in BAS_REFERENCE if a["account_number"] == account), None) == name

  def test_returns_strings_never_numbers(self) -> None:
    for role in ACCOUNT_ROLES:
      assert isinstance(resolve_account_role(SE, role), str)

  def test_is_frozen(self) -> None:
    assert isinstance(SE_BAS_ACCOUNT_ROLES, MappingProxyType)
    with pytest.raises(TypeError):
      SE_BAS_ACCOUNT_ROLES["bank"] = "1940"  # type: ignore[index]
    with pytest.raises(AttributeError):
      PINNED_JURISDICTION.jurisdiction = "NO"  # type: ignore[misc]


class TestPinnedJurisdiction:
  def test_is_the_jurisdiction_companies_jurisdiction_is_check_pinned_to(self) -> None:
    assert PINNED_JURISDICTION == AccountRoleScope(jurisdiction="SE")

  def test_resolves_exactly_like_a_company_row_in_that_jurisdiction(self) -> None:
    for role in ACCOUNT_ROLES:
      assert resolve_account_role(PINNED_JURISDICTION, role) == resolve_account_role(SE, role)


class TestResolveAccountRoleRefusals:
  def test_throws_for_a_jurisdiction_without_a_pack_instead_of_falling_back_to_sweden(self) -> None:
    err = caught(AccountRoleScope(jurisdiction="NO"), "bank")
    assert err.code == "ACCOUNT_ROLE_UNKNOWN_JURISDICTION"
    assert err.jurisdiction == "NO"
    assert err.role == "bank"
    assert err.name == "AccountRoleError"
    assert '"NO"' in str(err)

  @pytest.mark.parametrize("jurisdiction", ["", "se", "toString", "__proto__", "constructor"])
  def test_throws_for_jurisdiction(self, jurisdiction: str) -> None:
    assert caught(AccountRoleScope(jurisdiction=jurisdiction), "bank").code == "ACCOUNT_ROLE_UNKNOWN_JURISDICTION"

  def test_throws_for_a_string_that_is_not_a_role(self) -> None:
    err = caught(SE, "cash")
    assert err.code == "ACCOUNT_ROLE_UNKNOWN_ROLE"
    assert err.role == "cash"

  @pytest.mark.parametrize("role", ["toString", "__proto__", "hasOwnProperty"])
  def test_throws_for_prototype_key_as_a_role(self, role: str) -> None:
    assert caught(SE, role).code == "ACCOUNT_ROLE_UNKNOWN_ROLE"


class TestIsAccountRole:
  def test_accepts_every_role_and_nothing_else(self) -> None:
    for role in ACCOUNT_ROLES:
      assert is_account_role(role) is True
    for value in ["", "Bank", "toString", 1930, None, {}]:
      assert is_account_role(value) is False


class TestAPackThatDoesNotAnswerEveryRole:
  """partial-pack.test.ts: a pack that leaves roles out, as a country without a 12 % or 6 % rate will: the resolver
  must refuse those roles, never borrow another pack's."""

  @pytest.fixture(autouse=True)
  def _partial_pack(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(se_bas, "SE_BAS_ACCOUNT_ROLES", MappingProxyType({"bank": "1930", "output_vat_25": "2611"}))

  def test_answers_the_roles_it_has(self) -> None:
    assert resolve_account_role(SE, "bank") == "1930"
    assert resolve_account_role(SE, "output_vat_25") == "2611"

  def test_throws_account_role_not_in_pack_for_a_role_it_leaves_out(self) -> None:
    err = caught(SE, "output_vat_12")
    assert err.code == "ACCOUNT_ROLE_NOT_IN_PACK"
    assert err.role == "output_vat_12"
    assert err.jurisdiction == "SE"

  def test_refuses_an_se_only_role_a_pack_leaves_out_instead_of_borrowing_the_bas_number(self) -> None:
    err = caught(SE, "rot_rut_receivable")
    assert err.code == "ACCOUNT_ROLE_NOT_IN_PACK"
    assert err.role == "rot_rut_receivable"
