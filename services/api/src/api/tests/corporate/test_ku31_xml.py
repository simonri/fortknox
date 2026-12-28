"""Port of src/lib/bolaget/capital/__tests__/ku31-xml.test.ts (10). The bytes of the file are pinned by
tests/parity/corporate/test_parity_corporate_api02_ku31_xml.py."""

import re
import time
import xml.etree.ElementTree as ET
from typing import Any, cast

import pytest
from api.corporate.capital.ku31_xml import (
  KU31_BLANKETT_NUMBER,
  KU31_COMPONENT_NAMESPACE,
  KU31_NAMESPACE,
  Ku31FileInput,
  Ku31Recipient,
  Ku31ValidationError,
  KuPrefix,
  build_ku31_xml,
  file_org_number,
  luhn_valid,
  person_identity_kind,
  validate_ku31_file,
  validate_ku_common,
)


def _with_check(nine: str) -> str:
  return next(f"{nine}{d}" for d in range(10) if luhn_valid(f"{nine}{d}"))


ORG = _with_check("556000000")  # a legal person (third digit 6)
PERSON_1 = f"19{_with_check('800101123')}"
PERSON_2 = f"19{_with_check('750615234')}"
PERSON_3 = f"20{_with_check('010203345')}"
SAMORDNING = f"19{_with_check('900171456')}"  # day 11 + 60


def recipient(**over: Any) -> Ku31Recipient:
  row = {
    "specification_number": 1,
    "identity": PERSON_1,
    "first_name": "Anna",
    "last_name": "Ek",
    "street": None,
    "postal_code": None,
    "city": None,
    "amount": 50_000,
    **over,
  }
  return cast(Ku31Recipient, row)


def file(**over: Any) -> Ku31FileInput:
  row = {
    "income_year": 2026,
    "payer_org_number": ORG,
    "payer_name": "Exempel AB",
    "share_name": "Aktier i Exempel AB",
    "famansforetag": True,
    "contact": {"name": "Anna Ek", "phone": "+46701234567", "email": "anna@exempel.se"},
    "created_at": "2027-01-10T09:30:00",
    "program_name": "Accounted",
    "recipients": [recipient()],
    **over,
  }
  return cast(Ku31FileInput, row)


def ku31_children(xml: str, index: int = 0) -> list[str]:
  """The direct children of a <ku:KU31> block, in order."""
  block = list(ET.fromstring(xml.encode()).iter(f"{{{KU31_COMPONENT_NAMESPACE}}}KU31"))[index]
  return [child.tag.split("}")[1] for child in block]


def field(xml: str, name: str) -> list[str]:
  return [f"{code}={value}" for code, value in re.findall(rf'<ku:{name}(?: faltkod="(\d+)")?>([^<]*)</ku:{name}>', xml)]


def codes(input_: Ku31FileInput) -> list[str]:
  return [i["code"] for i in validate_ku31_file(input_)]


class TestIdentityChecks:
  def test_tells_a_personnummer_from_a_samordningsnummer_and_refuses_a_wrong_check_digit(self) -> None:
    assert person_identity_kind(PERSON_1) == "personnummer"
    assert person_identity_kind(SAMORDNING) == "samordningsnummer"
    assert person_identity_kind(f"{PERSON_1[:11]}{(int(PERSON_1[11]) + 1) % 10}") is None
    assert person_identity_kind("198013011234") is None
    assert file_org_number(ORG) == f"16{ORG}"


class TestBuildKu31Xml:
  def test_one_owner_the_root_sender_reporter_and_one_ku31_with_every_required_field(self) -> None:
    xml = build_ku31_xml(file())
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8" standalone="no"?>')
    assert f'<Skatteverket xmlns="{KU31_NAMESPACE}"' in xml
    assert f'xmlns:ku="{KU31_COMPONENT_NAMESPACE}"' in xml
    assert 'omrade="Kontrolluppgifter"' in xml
    # Root sequence: Avsandare, Blankettgemensamt, Blankett+.
    root = ET.fromstring(xml.encode())
    assert [child.tag.split("}")[1] for child in root] == ["Avsandare", "Blankettgemensamt", "Blankett"]
    assert [child.tag.split("}")[1] for child in root[0]] == ["Programnamn", "Organisationsnummer", "TekniskKontaktperson", "Skapad"]
    assert field(xml, "UppgiftslamnarePersOrgnr") == [f"=16{ORG}"]
    assert root[2].get("nummer") == KU31_BLANKETT_NUMBER
    assert [child.tag.split("}")[1] for child in root[2]] == ["Arendeinformation", "Blankettinnehall"]
    assert field(xml, "Arendeagare") == [f"=16{ORG}"]
    assert field(xml, "Period") == ["=2026"]

    assert ku31_children(xml) == [
      "UppgiftslamnareKU31",
      "Delagare",
      "Inkomstar",
      "Specifikationsnummer",
      "VPNamn",
      "UtbetaldUtdelning",
      "InkomsttagareKU31",
    ]
    assert field(xml, "UppgiftslamnarId") == [f"201=16{ORG}"]
    assert field(xml, "NamnUppgiftslamnare") == ["202=Exempel AB"]
    assert field(xml, "Delagare") == ["061=1"]
    assert field(xml, "Inkomstar") == ["203=2026"]
    assert field(xml, "Specifikationsnummer") == ["570=1"]
    assert field(xml, "VPNamn") == ["571=Aktier i Exempel AB"]
    assert field(xml, "UtbetaldUtdelning") == ["574=50000"]
    assert field(xml, "Inkomsttagare") == [f"215={PERSON_1}"]
    assert field(xml, "Fornamn") == ["216=Anna"]
    assert field(xml, "Efternamn") == ["217=Ek"]
    # No tax is withheld on a dividend outside Euroclear: fields 001-003 never appear.
    assert not re.search(r'faltkod="00[123]"', xml)
    # A personnummer needs no address (controls 059-061 and 144-146 apply to 222 and samordningsnummer only).
    assert 'faltkod="218"' not in xml

  def test_three_owners_one_blankett_each_sorted_by_specification_number_062_when_not_a_famansforetag(self) -> None:
    xml = build_ku31_xml(
      file(
        famansforetag=False,
        recipients=[
          recipient(specification_number=3, identity=PERSON_3, first_name="Cia", last_name="Berg", amount=10),
          recipient(specification_number=1, identity=PERSON_1, amount=600),
          recipient(specification_number=2, identity=PERSON_2, first_name=None, last_name=None, amount=390),
        ],
      )
    )
    assert xml.count('<ku:Blankett nummer="2322">') == 3
    assert field(xml, "Specifikationsnummer") == ["570=1", "570=2", "570=3"]
    assert field(xml, "Inkomsttagare") == [f"215={PERSON_1}", f"215={PERSON_2}", f"215={PERSON_3}"]
    assert field(xml, "UtbetaldUtdelning") == ["574=600", "574=390", "574=10"]
    assert field(xml, "DelagareEjFamansforetag") == ["062=1", "062=1", "062=1"]
    assert "<ku:Delagare " not in xml
    # The one without a full name carries none (216 and 217 are optional with a personnummer).
    assert ku31_children(xml, 1) == [
      "UppgiftslamnareKU31",
      "DelagareEjFamansforetag",
      "Inkomstar",
      "Specifikationsnummer",
      "VPNamn",
      "UtbetaldUtdelning",
      "InkomsttagareKU31",
    ]
    assert field(xml, "Fornamn") == ["216=Anna", "216=Cia"]

  def test_a_samordningsnummer_carries_the_name_and_the_address(self) -> None:
    """Controls 142-146."""
    xml = build_ku31_xml(file(recipients=[recipient(identity=SAMORDNING, street="Storgatan 1", postal_code="11122", city="Stockholm")]))
    assert field(xml, "Gatuadress") == ["218=Storgatan 1"]
    assert field(xml, "Postnummer") == ["219=11122"]
    assert field(xml, "Postort") == ["220=Stockholm"]
    assert codes(file(recipients=[recipient(identity=SAMORDNING)])) == ["KU31_ADDRESS_REQUIRED"]

  def test_escapes_text(self) -> None:
    xml = build_ku31_xml(file(payer_name="Ek & Berg <AB>", share_name="Aktier i Ek & Berg"))
    assert "Ek &amp; Berg &lt;AB&gt;" in xml
    assert "Ek & Berg" not in xml

  def test_refuses_an_invalid_file_and_names_every_broken_rule(self) -> None:
    bad = file(
      payer_org_number="1234567890",
      contact={"name": "", "phone": "123456789012345678901", "email": "not-an-email"},
      recipients=[recipient(specification_number=0, identity="191212121219", amount=1.5), recipient(specification_number=0, last_name=None)],
    )
    assert set(codes(bad)) >= {
      "KU31_PAYER_ORG_NUMBER",
      "KU31_CONTACT_NAME",
      "KU31_CONTACT_PHONE",
      "KU31_CONTACT_EMAIL",
      "KU31_SPECIFICATION_NUMBER",
      "KU31_SPECIFICATION_DUPLICATE",
      "KU31_IDENTITY_INVALID",
      "KU31_AMOUNT",
      "KU31_NAME_INCOMPLETE",
    }
    with pytest.raises(Ku31ValidationError) as raised:
      build_ku31_xml(bad)
    assert raised.value.issues == validate_ku31_file(bad)
    assert codes(file(recipients=[])) == ["KU31_NO_RECIPIENTS"]

  def test_refuses_an_org_number_of_a_natural_person_as_the_payer(self) -> None:
    """OrganisationsnummerTYPE needs 16 and a third digit 2-9."""
    assert "KU31_PAYER_ORG_NUMBER" in codes(file(payer_org_number=PERSON_1[2:]))


def refuses(email: str, prefix: KuPrefix = "KU31") -> bool:
  """Whether the check every Kontrolluppgifter file shares refuses this contact email."""
  common = file(contact={"name": "Anna Ek", "phone": "+46701234567", "email": email})
  return any(i["field"] == "Kontaktperson.Epostadress" for i in validate_ku_common(common, prefix))


class TestTheContactEmailCheck:
  """KU31 and KU20."""

  @pytest.mark.parametrize(
    "email",
    [
      "anna@exempel.se",
      "anna.ek@exempel.se",
      "förnamn.efternamn@företaget.se",
      "Åsa.Öberg@Ängelholm.se",
      "o'brien@example.co.uk",
      "anna+ku31@exempel.se",
      "anna_ek@exempel.se",
      "anna-ek@sub-domain.exempel.se",
      "a@b.c",
      "1234@567.89",
      "a.b.c.d@e.f.g.h",
    ],
  )
  def test_accepts(self, email: str) -> None:
    assert not refuses(email)

  @pytest.mark.parametrize(
    "email",
    [
      "not-an-email",
      "",
      "@exempel.se",
      "anna@",
      "anna@exempel",
      ".anna@exempel.se",
      "anna@.exempel.se",
      "anna@exempel.se.",
      "anna@exempel..se",
      "anna ek@exempel.se",
      "anna@@exempel.se",
    ],
  )
  def test_refuses(self, email: str) -> None:
    assert refuses(email)

  def test_answers_at_once_for_a_typo_with_no_top_level_domain_up_to_the_longest_address(self) -> None:
    """Each character more in a refused address used to double the time the check took. The bound is checked after every address,
    shortest first, so a slow check fails on a short typo instead of never returning on the longest."""
    longest = f"{'ekonomiavdelningen.' * 12}foretaget@foretaget".ljust(254, "s")
    assert len(longest) == 254
    started = time.perf_counter()
    for email in ("ekonomi.foretaget@foretaget", "ekonomiavdelning.foretaget@foretaget", "ekonomiavdelningen.foretaget@foretaget", longest):
      for prefix in ("KU31", "KU20"):
        assert refuses(email, prefix)
        assert time.perf_counter() - started < 1
