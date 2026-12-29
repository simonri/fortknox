"""KU31 (Kontrolluppgift om utdelning m.m. på delägarrätter) as the XML file Skatteverket's e-service "Lämna kontrolluppgifter"
takes (filöverföring) (port of src/lib/bolaget/capital/ku31-xml.ts).

Built against Skatteverket's own schema for inkomstår 2026, version 12.0 (Kontrolluppgifter_12.0.xsd,
Kontrolluppgifter_COMPONENT_12.0.xsd and SKV_COMMON_12.0.xsd, schema dated 2026-06-25), the sample file "Income statements
reporting Swedish withholding tax on dividends (KU31) 2026", and "Field names and synchronisation checks 2026" (controls 053,
055-063, 085, 088, 142-146, 170, 214-216, 287, 291, 296, 297), all from
https://www.skatteverket.se/servicelankar/otherlanguages/englishengelska/moreonskatteverket/testserviceandtechnicalspecification.4.5b35a6251761e691420b362.html

The file this module writes, for a company outside Euroclear paying its own dividend to natural persons and estates (SFL 19:2-3):

  Skatteverket (omrade="Kontrolluppgifter")
    Avsandare: Programnamn, Organisationsnummer, TekniskKontaktperson, Skapad
    Blankettgemensamt / Uppgiftslamnare: UppgiftslamnarePersOrgnr, Kontaktperson
    Blankett nummer="2322" (one per recipient):
      Arendeinformation: Arendeagare, Period
      Blankettinnehall / KU31:
        UppgiftslamnareKU31 (201 org number, 202 name)
        Delagare 061 (fåmansföretag) or DelagareEjFamansforetag 062
        Inkomstar 203, Specifikationsnummer 570, VPNamn 571 (no ISIN), UtbetaldUtdelning 574 (whole kronor, öre dropped)
        InkomsttagareKU31: Inkomsttagare 215, Fornamn 216, Efternamn 217, and for a samordningsnummer Gatuadress 218,
        Postnummer 219, Postort 220

Identity numbers are 12 digits (personnummer or samordningsnummer with century; an org number prefixed 16), as
IdentitetsbeteckningForPersonTYPE requires; the check digit is verified here because the schema does not. No tax is withheld on a
dividend from a company outside Euroclear (SFL 10:18 p. 1), so fields 001-003 are never written.

Pure: no I/O. validate_ku31_file lists every rule the input breaks before anything is written; build_ku31_xml refuses an input
with errors."""

import re
from calendar import monthrange
from collections.abc import Callable, Sequence
from typing import Final, Literal, NotRequired, TypedDict

from api.common.invariants.org_number import is_legal_person_org_number
from api.common.js_json import js_number
from api.common.zod import js_length, js_trim
from api.money import Number, to_double
from api.payment_files.luhn import luhn_validate

KU31_SCHEMA_VERSION: Final = "12.0"
KU31_BLANKETT_NUMBER: Final = "2322"
KU31_NAMESPACE: Final = "http://xmls.skatteverket.se/se/skatteverket/ai/instans/infoForBeskattning/12.0"
KU31_COMPONENT_NAMESPACE: Final = "http://xmls.skatteverket.se/se/skatteverket/ai/komponent/infoForBeskattning/12.0"
KU31_COMMON_NAMESPACE: Final = "http://xmls.skatteverket.se/se/skatteverket/ai/gemensamt/infoForBeskattning/12.0"
KU31_SCHEMA_LOCATION: Final = (
  "http://xmls.skatteverket.se/se/skatteverket/ai/instans/infoForBeskattning/12.0 "
  + "http://xmls.skatteverket.se/se/skatteverket/ai/kontrolluppgift/instans/Kontrolluppgifter_12.0.xsd"
)
# The inkomstår schema 12.0 is for.
KU31_INCOME_YEAR: Final = 2026

type KuPrefix = Literal["KU31", "KU20"]


class Ku31Contact(TypedDict):
  name: str
  phone: str
  email: str


class KuRecipient(TypedDict):
  """A recipient as every kontrolluppgift names them."""

  specification_number: Number
  # 12 digits: personnummer or samordningsnummer with century.
  identity: str
  first_name: str | None
  last_name: str | None
  street: str | None
  postal_code: str | None
  city: str | None


class Ku31Recipient(KuRecipient):
  # Whole kronor (öre dropped).
  amount: Number


class KuFileCommon(TypedDict):
  """What every Kontrolluppgifter file (KU31, KU20) carries besides its blanketter."""

  income_year: Number
  # The paying company's org number, 10 digits.
  payer_org_number: str
  payer_name: str
  contact: Ku31Contact
  # Local time, YYYY-MM-DDTHH:MM:SS.
  created_at: str
  program_name: str


class Ku31FileInput(KuFileCommon):
  # The name of the share (field 571), e.g. "Aktier i Exempel AB".
  share_name: str
  # Field 061 (true) or 062 (false) for every recipient.
  famansforetag: bool
  recipients: Sequence[Ku31Recipient]


class Ku31Issue(TypedDict):
  code: str
  field: str
  message_sv: str
  specification_number: NotRequired[Number]


_TEN_DIGITS = re.compile(r"[0-9]{10}")
_PERSON_IDENTITY = re.compile(r"(?:18|19|20)[0-9]{10}")
# The part before the @ is one letter, digit or _ followed by any of those and - + . ': no repetition inside a repetition, which
# could split a refused address in exponentially many ways and keep the check busy for minutes on a typo.
_WORD = "A-Za-z0-9_åäöÅÄÖ"
_EMAIL = re.compile(rf"[{_WORD}][-+.'{_WORD}]*@[{_WORD}]+(?:[-.][{_WORD}]+)*\.[{_WORD}]+(?:[-.][{_WORD}]+)*")


def luhn_valid(ten_digits: str) -> bool:
  """Luhn check over the last ten digits (personnummer, samordningsnummer and org numbers alike)."""
  return _TEN_DIGITS.fullmatch(ten_digits) is not None and luhn_validate(ten_digits)


def _valid_date(year: int, month: int, day: int) -> bool:
  return 1 <= month <= 12 and 1 <= day <= monthrange(year, month)[1]


def person_identity_kind(identity: str) -> Literal["personnummer", "samordningsnummer"] | None:
  """None for a 12-digit identity that is neither (or fails its check digit)."""
  if not _PERSON_IDENTITY.fullmatch(identity) or not luhn_valid(identity[2:]):
    return None
  year, month, day = int(identity[:4]), int(identity[4:6]), int(identity[6:8])
  if _valid_date(year, month, day):
    return "personnummer"
  if day > 60 and _valid_date(year, month, day - 60):
    return "samordningsnummer"
  return None


def file_org_number(org_number10: str) -> str:
  """The org number in the form the file takes: 16 and ten digits (OrganisationsnummerTYPE)."""
  return f"16{org_number10}"


def _text_ok(value: str | None, max_length: int) -> bool:
  return isinstance(value, str) and js_length(js_trim(value)) > 0 and js_length(value) <= max_length


def whole_between(value: Number, low: int, high: int) -> bool:
  number = to_double(value)
  return number.is_integer() and low <= number <= high


def validate_ku_common(input_: KuFileCommon, prefix: KuPrefix) -> list[Ku31Issue]:
  """The checks every Kontrolluppgifter file shares: inkomstår, the uppgiftslämnare's org number and name, the contact person and
  the program. Codes carry the form's prefix (KU31_..., KU20_...)."""
  issues: list[Ku31Issue] = []

  def push(code: str, field: str, message_sv: str) -> None:
    issues.append({"code": f"{prefix}_{code}", "field": field, "message_sv": message_sv})

  payer, contact = input_["payer_org_number"], input_["contact"]
  if not whole_between(input_["income_year"], 2000, 2099):
    push("INCOME_YEAR", "203", "Inkomståret är ogiltigt.")
  # OrganisationsnummerTYPE: 16 followed by a third digit 2-9 (a legal person), and the check digit.
  if not luhn_valid(payer) or not is_legal_person_org_number(payer):
    push(
      "PAYER_ORG_NUMBER",
      "201",
      "Bolagets organisationsnummer saknas eller är ogiltigt. Kontrollera det under Inställningar → Företaget → Företagsuppgifter.",
    )
  if not _text_ok(input_["payer_name"], 50):
    push("PAYER_NAME", "202", "Bolagets namn saknas.")
  if not _text_ok(contact["name"], 50):
    push("CONTACT_NAME", "Kontaktperson.Namn", "Ange kontaktpersonens namn (högst 50 tecken).")
  if not _text_ok(contact["phone"], 20):
    push("CONTACT_PHONE", "Kontaktperson.Telefon", "Ange kontaktpersonens telefonnummer (högst 20 tecken).")
  email = contact["email"]
  if not (isinstance(email, str) and js_length(email) <= 254 and _EMAIL.fullmatch(email)):
    push("CONTACT_EMAIL", "Kontaktperson.Epostadress", "Ange en giltig e-postadress till kontaktpersonen.")
  if not _text_ok(input_["program_name"], 50):
    push("PROGRAM", "Programnamn", "Programnamn saknas.")
  return issues


# (code, field, message_sv)
type KuFieldIssue = tuple[str, str, str]


def _name_and_address_issues(prefix: KuPrefix, r: KuRecipient, *, samordningsnummer: bool) -> list[KuFieldIssue]:
  issues: list[KuFieldIssue] = []
  has_first, has_last = _text_ok(r["first_name"], 50), _text_ok(r["last_name"], 50)
  if has_first != has_last:
    issues.append((f"{prefix}_NAME_INCOMPLETE", "216", "Ange både förnamn och efternamn."))
  if samordningsnummer:
    # Controls 142-146: a samordningsnummer needs the name and the address.
    if not has_first or not has_last:
      issues.append((f"{prefix}_NAME_REQUIRED", "216", "En mottagare med samordningsnummer behöver för- och efternamn."))
    if not _text_ok(r["street"], 50) or not _text_ok(r["postal_code"], 9) or not _text_ok(r["city"], 50):
      message = "En mottagare med samordningsnummer behöver gatuadress, postnummer och postort."
      issues.append((f"{prefix}_ADDRESS_REQUIRED", "218", message))
  return issues


def validate_ku_recipients[R: KuRecipient](
  prefix: KuPrefix, payer_org_number: str, recipients: Sequence[R], amount_issues: Callable[[R], list[KuFieldIssue]]
) -> list[Ku31Issue]:
  """The checks every form makes of its recipients, with the form's own checks of its amounts in their place among them."""
  issues: list[Ku31Issue] = []
  specs: set[Number] = set()
  for r in recipients:
    spec = r["specification_number"]
    found: list[KuFieldIssue] = []
    if not whole_between(spec, 1, 9_999_999_999):
      found.append((f"{prefix}_SPECIFICATION_NUMBER", "570", "Specifikationsnumret är ogiltigt."))
    if spec in specs:
      found.append((f"{prefix}_SPECIFICATION_DUPLICATE", "570", "Två kontrolluppgifter har samma specifikationsnummer."))
    specs.add(spec)
    kind = person_identity_kind(r["identity"])
    if not kind:
      found.append((f"{prefix}_IDENTITY_INVALID", "215", "Personnumret är ogiltigt."))
    if r["identity"] == file_org_number(payer_org_number):
      found.append((f"{prefix}_IDENTITY_IS_PAYER", "215", "Mottagaren kan inte vara bolaget självt."))
    found += [*amount_issues(r), *_name_and_address_issues(prefix, r, samordningsnummer=kind == "samordningsnummer")]
    issues += [{"code": code, "field": field, "message_sv": message, "specification_number": spec} for code, field, message in found]
  return issues


_COMPANY_FIELDS = ("203", "201", "202")


def validate_ku31_file(input_: Ku31FileInput) -> list[Ku31Issue]:
  issues: list[Ku31Issue] = []

  def push(code: str, field: str, message_sv: str) -> None:
    issues.append({"code": code, "field": field, "message_sv": message_sv})

  common = validate_ku_common(input_, "KU31")
  issues.extend(i for i in common if i["field"] in _COMPANY_FIELDS)
  if not _text_ok(input_["share_name"], 50):
    push("KU31_SHARE_NAME", "571", "Aktiens namn saknas.")
  issues.extend(i for i in common if i["field"] not in _COMPANY_FIELDS)
  if not input_["recipients"]:
    push("KU31_NO_RECIPIENTS", "Blankett", "Det finns ingen utdelning att lämna kontrolluppgift för.")

  def amount(r: Ku31Recipient) -> list[KuFieldIssue]:
    return [] if whole_between(r["amount"], 0, 9_999_999_999) else [("KU31_AMOUNT", "574", "Utdelningsbeloppet är ogiltigt.")]

  return [*issues, *validate_ku_recipients("KU31", input_["payer_org_number"], input_["recipients"], amount)]


def escape_xml(text: str) -> str:
  return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;")


def el(name: str, value: str | Number, faltkod: str | None = None) -> str:
  """One component element, with its field code when it has one."""
  attr = f' faltkod="{faltkod}"' if faltkod else ""
  content = value if isinstance(value, str) else js_number(to_double(value))
  return f"<ku:{name}{attr}>{escape_xml(content)}</ku:{name}>"


def ku_file_opening(input_: KuFileCommon) -> list[str]:
  """The opening of a Kontrolluppgifter file (schema 12.0) up to the first blankett: the root, the Avsandare and the
  Blankettgemensamt with the uppgiftslämnare and the contact person. The caller adds its blanketter and closes with
  '</Skatteverket>'."""
  payer, person = file_org_number(input_["payer_org_number"]), input_["contact"]

  def contact(tag: Literal["Kontaktperson", "TekniskKontaktperson"]) -> list[str]:
    return [
      f"    <ku:{tag}>",
      f"      {el('Namn', person['name'])}",
      f"      {el('Telefon', person['phone'])}",
      f"      {el('Epostadress', person['email'])}",
      f"    </ku:{tag}>",
    ]

  return [
    '<?xml version="1.0" encoding="UTF-8" standalone="no"?>',
    f'<Skatteverket xmlns="{KU31_NAMESPACE}" xmlns:gm="{KU31_COMMON_NAMESPACE}" xmlns:ku="{KU31_COMPONENT_NAMESPACE}" '
    + f'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" omrade="Kontrolluppgifter" xsi:schemaLocation="{KU31_SCHEMA_LOCATION}">',
    "  <ku:Avsandare>",
    f"    {el('Programnamn', input_['program_name'])}",
    f"    {el('Organisationsnummer', payer)}",
    *contact("TekniskKontaktperson"),
    f"    {el('Skapad', input_['created_at'])}",
    "  </ku:Avsandare>",
    "  <ku:Blankettgemensamt>",
    "    <ku:Uppgiftslamnare>",
    f"      {el('UppgiftslamnarePersOrgnr', payer)}",
    *(f"  {line}" for line in contact("Kontaktperson")),
    "    </ku:Uppgiftslamnare>",
    "  </ku:Blankettgemensamt>",
  ]


def ku_recipient_lines(r: KuRecipient) -> list[str]:
  """What an Inkomsttagare element holds: the identity, the name and, for a samordningsnummer, the address."""
  lines = [el("Inkomsttagare", r["identity"], "215")]
  if r["first_name"] and r["last_name"]:
    lines += [el("Fornamn", js_trim(r["first_name"]), "216"), el("Efternamn", js_trim(r["last_name"]), "217")]
  if person_identity_kind(r["identity"]) == "samordningsnummer":
    address = (("Gatuadress", r["street"], "218"), ("Postnummer", r["postal_code"], "219"), ("Postort", r["city"], "220"))
    lines += [el(name, js_trim(value or ""), code) for name, value, code in address]
  return lines


def ku_blankett(form: KuPrefix, number: str, input_: KuFileCommon, content: Sequence[str]) -> list[str]:
  """One blankett of the form around its `content` (the lines inside the form's element)."""
  return [
    f'  <ku:Blankett nummer="{number}">',
    "    <ku:Arendeinformation>",
    f"      {el('Arendeagare', file_org_number(input_['payer_org_number']))}",
    f"      {el('Period', input_['income_year'])}",
    "    </ku:Arendeinformation>",
    "    <ku:Blankettinnehall>",
    f"      <ku:{form}>",
    *(f"        {line}" for line in content),
    f"      </ku:{form}>",
    "    </ku:Blankettinnehall>",
    "  </ku:Blankett>",
  ]


def ku_payer_lines(form: KuPrefix, input_: KuFileCommon) -> list[str]:
  return [
    f"<ku:Uppgiftslamnare{form}>",
    f"  {el('UppgiftslamnarId', file_org_number(input_['payer_org_number']), '201')}",
    f"  {el('NamnUppgiftslamnare', input_['payer_name'], '202')}",
    f"</ku:Uppgiftslamnare{form}>",
  ]


class Ku31ValidationError(Exception):
  def __init__(self, issues: list[Ku31Issue]) -> None:
    self.issues = issues
    super().__init__(f"KU31 file invalid: {', '.join(i['code'] for i in issues)}")


def build_ku31_xml(input_: Ku31FileInput) -> str:
  """The KU31 XML file. Raises Ku31ValidationError when validate_ku31_file finds anything."""
  issues = validate_ku31_file(input_)
  if issues:
    raise Ku31ValidationError(issues)
  out = ku_file_opening(input_)
  for r in sorted(input_["recipients"], key=lambda r: to_double(r["specification_number"])):
    content = [
      *ku_payer_lines("KU31", input_),
      el("Delagare", 1, "061") if input_["famansforetag"] else el("DelagareEjFamansforetag", 1, "062"),
      el("Inkomstar", input_["income_year"], "203"),
      el("Specifikationsnummer", r["specification_number"], "570"),
      el("VPNamn", input_["share_name"], "571"),
      el("UtbetaldUtdelning", r["amount"], "574"),
      "<ku:InkomsttagareKU31>",
      *(f"  {line}" for line in ku_recipient_lines(r)),
      "</ku:InkomsttagareKU31>",
    ]
    out += ku_blankett("KU31", KU31_BLANKETT_NUMBER, input_, content)
  out += ["</Skatteverket>", ""]
  return "\n".join(out)
