"""Port of src/lib/salary/ku/ku10-generator.ts: the KU10 kontrolluppgift XML (Skatteverket KU 12.0) for a calendar
year. The inputs keep the TS interfaces' camelCase keys (KU10CompanyData, KU10EmployeeData), so the file is built
from the same shape the route aggregates. Byte-exact against the TS (tests/parity/salary/ku10_xml)."""

import re
from collections.abc import Mapping
from typing import Any

from api.common.invariants.org_number import strip_org_number_formatting
from api.common.js_error import UNDEFINED, js_str
from api.common.js_json import js_number
from api.common.xml import escape_xml
from api.companies.branding_config import get_branding
from api.money import js_math_round, to_double
from api.salary.personnummer import decrypt_personnummer

_KU_ORG_NUMBER_PATTERN = re.compile(r"16[0-9]{2}[2-9][0-9]{7}")


class KU10OrgNumberError(ValueError):
  pass


def _normalize_ku_org_number(raw: str) -> str:
  """The employer identity in the KU schema's 12-digit `16`-prefixed form (the XSD does not check the digit)."""
  cleaned = strip_org_number_formatting(raw)
  normalized = f"16{cleaned}" if re.fullmatch(r"[0-9]{10}", cleaned) else cleaned
  if not _KU_ORG_NUMBER_PATTERN.fullmatch(normalized):
    raise KU10OrgNumberError("KU10 kan inte genereras: organisationsnumret måste innehålla 10 siffror eller 12 siffror med prefixet 16.")
  return normalized


def _whole(amount: Any) -> str:
  """`${Math.round(x)}` of a JS number (-0 prints 0)."""
  return js_number(js_math_round(to_double(amount)))


def _positive(value: Any) -> bool:
  return value is not None and to_double(value) > 0


def generate_ku10_xml(company: Mapping[str, Any], employees: list[Mapping[str, Any]]) -> str:
  lines: list[str] = []
  org_nr = _normalize_ku_org_number(company["orgNumber"])

  lines.append('<?xml version="1.0" encoding="UTF-8"?>')
  lines.append('<Skatteverket xmlns="http://xmls.skatteverket.se/se/skatteverket/ai/instans/infoForBeskworksgivku/1.0"')
  lines.append('  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">')

  lines.append("  <Avsandare>")
  lines.append(f"    <Programnamn>{escape_xml(get_branding().app_name.lower())}</Programnamn>")
  lines.append(f"    <Organisationsnummer>{org_nr}</Organisationsnummer>")
  lines.append("    <TekniskKontaktperson>")
  lines.append(f"      <Namn>{escape_xml(company['contactName'])}</Namn>")
  lines.append(f"      <Telefon>{escape_xml(company['contactPhone'])}</Telefon>")
  lines.append(f"      <Epostadress>{escape_xml(company['contactEmail'])}</Epostadress>")
  lines.append("    </TekniskKontaktperson>")
  lines.append("  </Avsandare>")

  lines.append("  <Blankettgemensamt>")
  lines.append("    <Uppgiftslamnare>")
  lines.append(f"      <UppgiftslamnarId>{org_nr}</UppgiftslamnarId>")
  lines.append(f"      <NamnUppgiftslamnare>{escape_xml(company['companyName'])}</NamnUppgiftslamnare>")
  lines.append("    </Uppgiftslamnare>")
  lines.append("  </Blankettgemensamt>")

  for emp in employees:
    try:
      pnr = decrypt_personnummer(emp["personnummer"])
    except Exception:
      pnr = "000000000000"

    lines.append("  <Blankett>")
    lines.append("    <Arendeinformation>")
    lines.append(f"      <Arendeagare>{org_nr}</Arendeagare>")
    lines.append(f"      <Period>{company['year']}</Period>")
    lines.append("    </Arendeinformation>")
    lines.append("    <Blankettinnehall>")
    lines.append("      <KU10>")
    lines.append(f'        <Personnummer faltkod="215">{pnr}</Personnummer>')
    lines.append(f'        <Specifikationsnummer faltkod="570">{js_str(emp.get("specificationNumber", UNDEFINED))}</Specifikationsnummer>')

    if _positive(emp.get("totalGross")):
      lines.append(f'        <KontantBruttoloen faltkod="011">{_whole(emp["totalGross"])}</KontantBruttoloen>')
    if _positive(emp.get("totalTax")):
      lines.append(f'        <AvdragenSkatt faltkod="001">{_whole(emp["totalTax"])}</AvdragenSkatt>')
    if _positive(emp.get("benefitCar")):
      lines.append(f'        <FormanBil faltkod="012">{_whole(emp["benefitCar"])}</FormanBil>')
    if _positive(emp.get("benefitHousing")):
      lines.append(f'        <FormanBostad faltkod="014">{_whole(emp["benefitHousing"])}</FormanBostad>')
    if _positive(emp.get("benefitMeals")):
      lines.append(f'        <FormanKost faltkod="015">{_whole(emp["benefitMeals"])}</FormanKost>')
    if _positive(emp.get("benefitOther")):
      lines.append(f'        <FormanOvrigt faltkod="019">{_whole(emp["benefitOther"])}</FormanOvrigt>')
    if _positive(emp.get("totalAvgifterBasis")):
      lines.append(f'        <UnderlagArbAvg faltkod="020">{_whole(emp["totalAvgifterBasis"])}</UnderlagArbAvg>')
    if emp.get("employmentStart"):
      lines.append(f'        <Anstallningsdatum faltkod="008">{emp["employmentStart"].replace("-", "")}</Anstallningsdatum>')
    if emp.get("employmentEnd"):
      lines.append(f'        <Avgangsdatum faltkod="009">{emp["employmentEnd"].replace("-", "")}</Avgangsdatum>')

    lines.append("      </KU10>")
    lines.append("    </Blankettinnehall>")
    lines.append("  </Blankett>")

  lines.append("</Skatteverket>")
  return "\n".join(lines)
