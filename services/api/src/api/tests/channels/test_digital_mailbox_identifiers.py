"""Port of the identifiers cases of src/lib/digital-mailboxes/__tests__/identifiers-and-tokens.test.ts (its token cache cases are
in test_digital_mailbox_http.py)."""

from api.notifications.digital_mailboxes.identifiers import (
  org_number_from_vat_number,
  payslip_employer_contact,
  personnummer12,
  phone_to_e164,
  swedish_vat_number,
)


def test_turns_an_organisationsnummer_into_the_vat_shape_both_providers_use_and_back() -> None:
  assert swedish_vat_number("442005-9208") == "SE442005920801"
  assert swedish_vat_number("164420059208") == "SE442005920801"
  assert swedish_vat_number("442005-9209") is None
  assert org_number_from_vat_number("SE442005920801") == "4420059208"
  assert org_number_from_vat_number("se 442005920801") == "4420059208"
  assert org_number_from_vat_number("DE123") is None
  assert org_number_from_vat_number(None) is None


def test_expands_and_validates_a_personnummer_to_twelve_digits() -> None:
  assert personnummer12("500118-2046") == "195001182046"
  assert personnummer12("195001182046") == "195001182046"
  assert personnummer12("500118-2047") is None
  assert personnummer12(None) is None


def test_normalises_swedish_mobile_numbers_to_e164() -> None:
  for written in ("070-123 45 67", "+46 70 123 45 67", "0046701234567", "46701234567"):
    assert phone_to_e164(written) == "+46701234567", written
  for unusable in ("12", "", None, "call me", "0", "+0701234567"):
    assert phone_to_e164(unusable) is None, unusable


def test_reads_the_employer_contact_a_payslip_carries_phone_in_national_form_or_none_while_one_is_missing() -> None:
  employer: dict[str, str | None] = {
    "name": "Exempel AB",
    "orgNumber": "4420059208",
    "streetAddress": " Storgatan 1 ",
    "postalCode": "111 22",
    "city": "Stockholm",
    "country": "SE",
    "email": "lon@example.test",
    "phone": "08-465 004 05",
  }
  assert payslip_employer_contact(employer) == {
    "streetAddress": "Storgatan 1",
    "postalCode": "111 22",
    "city": "Stockholm",
    "email": "lon@example.test",
    "phone": "0846500405",
  }
  abroad = payslip_employer_contact({**employer, "phone": "+44 20 7946 0958"})
  assert abroad is not None
  assert abroad["phone"] == "+442079460958"
  for missing in ({"streetAddress": "  "}, {"email": "inte-en-adress"}, {"phone": None}, {"city": None}):
    assert payslip_employer_contact({**employer, **missing}) is None, missing
