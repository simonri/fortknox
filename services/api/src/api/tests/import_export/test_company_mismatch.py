"""Port of src/extensions/general/arcim-migration/lib/__tests__/company-mismatch-message.test.ts (3 cases). PH 193: a
bookkeeper connected Fortnox while still in their own company; the login opened the client company and the refusal only
said to choose again at the provider, which could never help. The message names the company the connection opened and both
ways out."""

import pytest
from api.migration_providers.company_mismatch import company_mismatch_messages
from api.migration_providers.provider_client import ProviderCompanyMismatchError


def _messages(name: str | None = "Klientbolaget AB") -> tuple[str, str]:
  return company_mismatch_messages(ProviderCompanyMismatchError("5560160680", "5567037485", name))


def test_names_the_opened_company_and_both_org_numbers_and_points_to_add_company() -> None:
  sv, en = _messages()
  assert "Anslutningen gäller Klientbolaget AB (org.nr 556703-7485)" in sv
  assert "inte företaget du importerar till (org.nr 556016-0680)" in sv
  assert "Ska Klientbolaget AB flyttas till Fortknox? Välj då Lägg till företag" in sv
  assert "Annars: anslut igen och välj rätt företag." in sv
  assert "Klientbolaget AB (org. no. 556703-7485)" in en
  assert "Add company" in en


@pytest.mark.parametrize("name", [None, "  "])
def test_still_names_the_org_number_when_the_provider_reported_no_company_name(name: str | None) -> None:
  sv, en = _messages(name)
  assert "Anslutningen gäller ett annat företag (org.nr 556703-7485)" in sv
  assert "Ska det företaget flyttas till Fortknox?" in sv
  assert "another company (org. no. 556703-7485)" in en


def test_never_uses_an_em_or_en_dash() -> None:
  assert not {"\u2013", "\u2014"} & set("".join(_messages()))
