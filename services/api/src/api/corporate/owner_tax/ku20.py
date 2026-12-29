"""KU20 per inkomstår from the owner loan register (port of src/lib/bolaget/owner-tax/ku20.ts): the interest the company paid to natural
persons on loans they gave it (SFL 17:1-3; Skatteverket's KU20 guidance: interest on a delägare's loan is reported in field 503, field 061
marked; a fåmansföretag withholds 30 % tax, field 001, SFL 10:15). One kontrolluppgift per recipient, the year's interest on all their
loans summed first.

Interest to a legal person gets no KU20. The file is the Kontrolluppgifter schema 12.0 (inkomstår 2026), downloaded by an owner or
administrator only: personnummer are read and decrypted here and nowhere else. The contact person is the one the company gave for KU31
the same year."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.agent.service import require_company_admin
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.js_error import js_slice
from api.corporate import people
from api.corporate.capital import ku31
from api.corporate.capital.values import kr, refused
from api.corporate.owner_tax import insiders, repository
from api.corporate.owner_tax.ku20_xml import KU20_INCOME_YEAR, Ku20FileInput, Ku20Recipient, build_ku20_xml, validate_ku20_file
from api.corporate.owner_tax.loans import OWNER_INTEREST_WITHHOLDING, FamansAnswer, famans_for_year
from api.corporate.types import RegisterParty
from api.models.platform import Ku20SpecificationNumber
from api.money import round_ore, sum_ore, truncate_to_whole_kronor
from api.parties.collation import sv_key


@dataclass(slots=True)
class _YearInterest:
  interest: Decimal = Decimal(0)
  tax: Decimal = Decimal(0)
  related: bool = False


async def _interest_paid(ctx: OperationContext, year: int) -> dict[str, _YearInterest]:
  """Per lender, the year's interest on the loans the company took from them."""
  loans = {loan["id"]: loan for loan in await repository.owner_loans(ctx.session, ctx.company_id)}
  totals: dict[str, _YearInterest] = {}
  for row in await repository.loan_interest(ctx.session, ctx.company_id, year):
    loan = loans.get(row["owner_loan_id"])
    if not loan or loan["direction"] != "borrows" or loan["status"] == "cancelled" or row["interest_amount"] <= 0:
      continue
    total = totals.setdefault(loan["party_id"], _YearInterest())
    total.interest = round_ore(total.interest + row["interest_amount"])
    total.tax = round_ore(total.tax + row["tax_withheld"])
    total.related = total.related or loan["relation"] == "related_person"
  return totals


def _recipient_view(party_id: str, paid: _YearInterest, party: RegisterParty | None, *, delagare: bool) -> dict[str, Any]:
  """`identity`: the masked personnummer, never the full one. `reported_*`: fields 503 and 001, whole kronor, öre dropped. `delagare`:
  field 061, a delägare in a fåmansföretag or a närstående. `expected_tax`: 30 % of the interest for a delägare, None otherwise."""
  masked = party["personnummer_masked"] if party else None
  return {
    "party_id": party_id,
    "name": party["name"] if party else "",
    "identity": masked,
    "interest": paid.interest,
    "tax_withheld": paid.tax,
    "reported_interest": truncate_to_whole_kronor(paid.interest),
    "reported_tax": truncate_to_whole_kronor(paid.tax),
    "delagare": delagare,
    "expected_tax": round_ore(paid.interest * OWNER_INTEREST_WITHHOLDING) if delagare else None,
    "reason": None if masked else "personnummer_missing",
  }


def _blockers(year: int, recipients: Sequence[Mapping[str, Any]], settings: Mapping[str, Any], org_number: str | None) -> list[dict[str, str]]:
  blockers: list[dict[str, str]] = []

  def block(code: str, message_sv: str, **extra: str) -> None:
    blockers.append({"code": code, **extra, "message_sv": message_sv})

  if year != KU20_INCOME_YEAR:
    block(
      "KU20_SCHEMA_YEAR",
      f"Filen kan skapas för inkomstår {KU20_INCOME_YEAR} (Skatteverkets schema {ku31.KU31_SCHEMA_VERSION}). "
      + f"Lämna kontrolluppgifter för {year} i Skatteverkets e-tjänst.",
    )
  if not recipients:
    block(
      "KU20_NO_RECIPIENTS",
      f"Ingen ränta till fysiska personer är registrerad för {year}. Registrera årets ränta på lånen från ägare och närstående.",
    )
  for r in recipients:
    if r["reason"] == "personnummer_missing":
      message = f"{r['name'] or 'En mottagare'} saknar personnummer. Lägg till det under Bolaget, Aktiebok (personens uppgifter)."
      block("KU20_PERSONNUMMER_MISSING", message, party_id=r["party_id"])
  if not (settings.get("contact_name") and settings.get("contact_phone") and settings.get("contact_email")):
    block(
      "KU20_CONTACT_MISSING",
      "Ange kontaktperson med namn, telefon och e-post under Kapital och utdelning, KU31 (samma kontaktperson gäller KU20).",
    )
  if not org_number:
    block("KU20_PAYER_ORG_NUMBER", "Bolagets organisationsnummer saknas. Ange det under Inställningar → Företaget → Företagsuppgifter.")
  return blockers


def _warnings(year: int, recipients: Sequence[Mapping[str, Any]], famans: FamansAnswer) -> list[dict[str, str]]:
  warnings = [
    {
      "code": "KU20_WITHHOLDING_EXPECTED",
      "party_id": r["party_id"],
      "message_sv": f"{r['name']}: ett fåmansföretag gör skatteavdrag med 30 % på ränta till en delägare ({kr(r['expected_tax'])} kr), "
      + f"registrerat är {kr(r['tax_withheld'])} kr.",
    }
    for r in recipients
    if r["expected_tax"] is not None and r["tax_withheld"] != r["expected_tax"]
  ]
  if not famans["confirmed"]:
    message = (
      f"Om bolaget är ett fåmansföretag {year} är inte bekräftat; aktieboken tyder på att det {'är' if famans['famansforetag'] else 'inte är'} "
      + "det. Svara under Kapital och utdelning, KU31."
    )
    warnings.append({"code": "KU20_FAMANS_UNCONFIRMED", "message_sv": message})
  return warnings


async def load_ku20_status(ctx: OperationContext, year: int) -> dict[str, Any]:
  """`legal_person_interest`: interest to companies in the year, which gets no KU20."""
  totals = await _interest_paid(ctx, year)
  famans = await famans_for_year(ctx, year)
  settings = await ku31.load_ku31_settings(ctx, year) or {}
  timeline = await insiders.load_insider_timeline(ctx)
  parties = await people.load_register_parties(ctx.session, ctx.company_id, list(totals))
  holders = {*timeline(f"{year}-01-01").holders, *timeline(f"{year}-12-31").holders}

  recipients: list[dict[str, Any]] = []
  legal_person_interest = Decimal(0)
  for party_id, paid in totals.items():
    party = parties.get(party_id)
    if party and party["kind"] == "company":
      legal_person_interest = round_ore(legal_person_interest + paid.interest)
      continue
    delagare = famans["famansforetag"] and (party_id in holders or paid.related)
    recipients.append(_recipient_view(party_id, paid, party, delagare=delagare))
  name_key = await sv_key((r["name"] for r in recipients), ctx.session)
  recipients.sort(key=lambda r: (-r["interest"], name_key(r["name"])))

  blockers = _blockers(year, recipients, settings, (await ku31.company_identity(ctx))["org_number"])
  return {
    "income_year": year,
    "deadline": f"{year + 1}-01-31",
    "file_supported": year == KU20_INCOME_YEAR,
    "famansforetag": {"value": famans["famansforetag"], "confirmed": famans["confirmed"]},
    "recipients": recipients,
    "legal_person_interest": legal_person_interest,
    "contact": {"name": settings.get("contact_name"), "phone": settings.get("contact_phone"), "email": settings.get("contact_email")},
    "blockers": blockers,
    "warnings": _warnings(year, recipients, famans),
    "ready": not blockers,
  }


async def generate_ku20_file(ctx: OperationContext, year: int) -> OperationOutcome:
  """The KU20 file for a year ({filename, xml, recipients, total_reported}), for an owner or administrator only (it carries full
  personnummer). Refused while anything blocks it; the refusal lists the blockers."""
  message = "Bara ägare och administratörer kan hämta KU20-filen: den innehåller personnummer."
  forbidden: OperationOutcome | None = await require_company_admin(ctx.session, ctx.user_id, ctx.company_id, message)
  if forbidden:
    return forbidden
  status = await load_ku20_status(ctx, year)
  if not status["ready"]:
    return refused("KU20_NOT_READY", " ".join(b["message_sv"] for b in status["blockers"]), {"blockers": status["blockers"]})
  party_ids = [r["party_id"] for r in status["recipients"]]
  company = await ku31.company_identity(ctx)
  numbers = await ku31.specification_numbers(ctx, Ku20SpecificationNumber, year, party_ids)
  personnummer = await people.load_full_personnummer(ctx.session, ctx.company_id, party_ids)
  parties = await people.load_register_parties(ctx.session, ctx.company_id, party_ids)
  recipients: list[Ku20Recipient] = []
  for r in status["recipients"]:
    who = ku31.ku_recipient_identity(r["party_id"], r["name"], personnummer, parties)
    if who is None:
      return ku31.unreadable_personnummer("KU20", r)
    recipients.append(
      {
        # 0, which the file's own check refuses, for a recipient a concurrent download left without a number.
        "specification_number": numbers.get(r["party_id"], 0),
        **who,
        "interest": r["reported_interest"],
        "tax_withheld": r["reported_tax"],
        "delagare": r["delagare"],
      }
    )
  contact = status["contact"]
  file: Ku20FileInput = {
    "income_year": year,
    "payer_org_number": company["org_number"] or "",
    "payer_name": js_slice(company["name"], 50),
    "contact": {"name": contact["name"] or "", "phone": contact["phone"] or "", "email": contact["email"] or ""},
    "created_at": ku31.stockholm_timestamp(),
    "program_name": ku31.KU31_PROGRAM_NAME,
    "recipients": recipients,
  }
  issues = validate_ku20_file(file)
  if issues:
    # Issues name the field and the specification number, never the personnummer.
    blockers = [{key: value for key, value in issue.items() if key != "message_sv"} for issue in issues]
    return refused("KU20_NOT_READY", " ".join(i["message_sv"] for i in issues), {"blockers": blockers})
  return OperationOutcome(
    ok=True,
    data={
      "filename": f"KU20_{year}_{company['org_number']}.xml",
      "xml": build_ku20_xml(file),
      "recipients": len(recipients),
      "total_reported": sum_ore(r["interest"] for r in recipients),
    },
  )
