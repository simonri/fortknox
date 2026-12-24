"""Port of src/extensions/general/enable-banking/lib/__tests__/prefill-credentials.test.ts (8 cases):
buildPrefilledCredentials and companyIdDigits (api.open_banking.prefill_credentials, ported early by banking.api.03).
The TS's `undefined` answer is None."""

from api.open_banking.prefill_credentials import build_prefilled_credentials, company_id_digits

COMPANY_ID_DESCRIPTION = " ".join(
  [
    "For Swedish Corporates, this is their Organisation number or SHB number, and for Sole Traders (Enskild firma), it is",
    "their Personal number, all of which are 10 digits.",
  ]
)

# Verbatim shape from GET /aspsps?country=SE&psu_type=business (2026-09-14).
HANDELSBANKEN_BANKID = {
  "name": "BANKID",
  "title": "Bank ID",
  "approach": "DECOUPLED",
  "hidden_method": True,
  "credentials": [
    {
      "name": "userId",
      "title": "User ID",
      "required": True,
      "description": "Swedish social security number in the format YYYYMMDDXXXX",
      "template": "^(19|20)\\d{2}[01]\\d[0-3]\\d\\d{4}$",
    },
    {
      "name": "companyId",
      "title": "Company ID",
      "required": True,
      "description": COMPANY_ID_DESCRIPTION,
      "template": "^\\d{10}$",
    },
  ],
}

AB = "aktiebolag"
EF = "enskild_firma"


class TestCompanyIdDigits:
  def test_reads_the_12_digit_form_as_the_same_number(self) -> None:
    assert company_id_digits({"org_number": "165544556672", "entity_type": AB}) == "5544556672"

  def test_strips_the_hyphen_from_an_organisationsnummer(self) -> None:
    assert company_id_digits({"org_number": "554455-6672", "entity_type": AB}) == "5544556672"
    assert company_id_digits({"org_number": "5544556672", "entity_type": AB}) == "5544556672"

  def test_returns_null_when_the_number_is_missing_or_reads_as_none(self) -> None:
    assert company_id_digits({"org_number": None, "entity_type": AB}) is None
    assert company_id_digits({"org_number": "", "entity_type": AB}) is None
    assert company_id_digits({"org_number": "12345", "entity_type": AB}) is None
    assert company_id_digits({"org_number": "835544556672", "entity_type": AB}) is None


class TestBuildPrefilledCredentials:
  def test_prefills_company_id_for_a_method_that_declares_it_never_the_personnummer(self) -> None:
    assert build_prefilled_credentials(HANDELSBANKEN_BANKID, {"org_number": "554455-6672", "entity_type": AB}) == {"companyId": "5544556672"}

  def test_sends_nothing_for_a_sole_trader(self) -> None:
    # Nordea business wants 12 digits, Handelsbanken 10; a prefilled field is locked on the page.
    for org_number in ("8501011234", "850101-1234", "198501011234", "19850101-1234"):
      assert build_prefilled_credentials(HANDELSBANKEN_BANKID, {"org_number": org_number, "entity_type": EF}) is None

  def test_sends_nothing_when_the_method_declares_no_company_id_credential(self) -> None:
    swedbank = {"name": "BANKID", "approach": "DECOUPLED", "hidden_method": True}
    assert build_prefilled_credentials(swedbank, {"org_number": "554455-6672", "entity_type": AB}) is None
    assert build_prefilled_credentials(None, {"org_number": "554455-6672", "entity_type": AB}) is None

  def test_sends_nothing_when_the_value_would_fail_the_page_template(self) -> None:
    assert build_prefilled_credentials(HANDELSBANKEN_BANKID, {"org_number": None, "entity_type": AB}) is None
    assert build_prefilled_credentials(HANDELSBANKEN_BANKID, {"org_number": "55-68", "entity_type": AB}) is None
    twelve_digits = {"name": "X", "credentials": [{"name": "companyId", "template": "^\\d{12}$"}]}
    assert build_prefilled_credentials(twelve_digits, {"org_number": "554455-6672", "entity_type": AB}) is None

  def test_treats_an_unparsable_template_as_no_constraint(self) -> None:
    method = {"name": "X", "credentials": [{"name": "companyId", "template": "("}]}
    assert build_prefilled_credentials(method, {"org_number": "5544556672", "entity_type": AB}) == {"companyId": "5544556672"}
