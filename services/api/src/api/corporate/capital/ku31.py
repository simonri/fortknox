"""KU31 per inkomstår from the dividend register (port of src/lib/bolaget/capital/ku31.ts): who received what, what still blocks the
file, and the file itself.

Who gets a KU31 (SFL 19:2-3; Skatteverket's KU31 guidance): every natural person and estate (dödsbo) the company paid a dividend to
in the year. A Swedish legal person gets none; a foreign legal person only from an avstämningsbolag, which keeps no register here. So
a holder of kind 'company' is listed as not reported, never put in the file.

The inkomstår is the year of the dividend's betalningsdag: in a company outside Euroclear the dividend is at the holder's disposal on
the stämma day unless a later betalningsdag was decided, and is taxed when it is at their disposal (Skatteverket, KU31 guidance). Only
booked and paid dividends count; one still only decided is reported as a warning.

Amounts: field 574 is whole kronor with the öre dropped (truncate_to_whole_kronor, SFF 2011:1261 22:1, as every Skatteverket-bound
amount here), summed per recipient over the year's dividends first.

Personnummer: read from party_person_private and decrypted only in generate_ku31_file, for an owner or administrator, straight into
the file. Never stored here, never in a status answer, never in audit_log."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, TypedDict
from zoneinfo import ZoneInfo

from sqlalchemy.exc import DBAPIError

from api.agent.service import require_company_admin
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import normalize_org_number
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.companies.org_number import read_company_org_number
from api.corporate import people, share_register
from api.corporate import repository as corporate_repository
from api.corporate.capital import repository
from api.corporate.capital.dividends import load_distributions, load_dividends
from api.corporate.capital.famans import FamansDerivation, derive_famansforetag
from api.corporate.capital.ku31_xml import KU31_INCOME_YEAR, KU31_SCHEMA_VERSION, Ku31FileInput, Ku31Recipient, KuPrefix, build_ku31_xml, validate_ku31_file
from api.corporate.capital.values import refused
from api.corporate.types import RegisterParty
from api.models.platform import Ku31SpecificationNumber
from api.money import round_ore, sum_ore, truncate_to_whole_kronor
from api.parties.collation import sv_key

# The software that wrote the file, a wire identifier as the AGI's Programnamn.
KU31_PROGRAM_NAME: Final = "Accounted"
_WHITESPACE = js_re(r"\s+")


class CompanyIdentity(TypedDict):
  name: str
  org_number: str | None


class KuRecipientIdentity(TypedDict):
  # 12 digits: personnummer or samordningsnummer with century.
  identity: str
  first_name: str | None
  last_name: str | None
  street: str | None
  postal_code: str | None
  city: str | None


async def load_ku31_settings(ctx: OperationContext, year: int) -> dict[str, Any] | None:
  """{famansforetag, famansforetag_derived, famansforetag_confirmed_at, contact_name, contact_phone, contact_email, last_generated_at}."""
  return await repository.ku31_filing(ctx.session, ctx.company_id, year)


async def company_identity(ctx: OperationContext) -> CompanyIdentity:
  name = await corporate_repository.company_name(ctx.session, ctx.company_id)
  return {"name": js_trim(name or ""), "org_number": normalize_org_number(await read_company_org_number(ctx.session, ctx.company_id))}


async def famans_derivation_for(ctx: OperationContext, year: int) -> FamansDerivation:
  register = await share_register.load_share_register_data(ctx, min(f"{year}-12-31", today_iso_stockholm()))
  return derive_famansforetag(register["summary"]["holders"])


async def _year_recipients(ctx: OperationContext, dividends: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Decimal], dict[str, RegisterParty]]:
  """Per holder, the year's dividends, with the parties as the registers show them."""
  distributions = await load_distributions(ctx.session, ctx.company_id, [d["id"] for d in dividends])
  totals: dict[str, Decimal] = {}
  for rows in distributions.values():
    for row in rows:
      totals[row["party_id"]] = round_ore(totals.get(row["party_id"], Decimal(0)) + row["amount"])
  return totals, await people.load_register_parties(ctx.session, ctx.company_id, list(totals))


def _recipient_view(party_id: str, amount: Decimal, party: RegisterParty | None) -> dict[str, Any]:
  """`identity`: the masked personnummer or the org number, never the full personnummer. `amount` to the öre; `reported_amount` what
  field 574 reports. `reason`: why a holder is not in the file."""
  kind = party["kind"] if party else "person"
  masked = party["personnummer_masked"] if party else None
  reason = "legal_person" if kind == "company" else None if masked else "personnummer_missing"
  return {
    "party_id": party_id,
    "name": party["name"] if party else "",
    "kind": kind,
    "identity": party["org_number"] if party and kind == "company" else masked,
    "amount": amount,
    "reported_amount": truncate_to_whole_kronor(amount),
    "reported": kind == "person",
    "reason": reason,
  }


def _blockers(year: int, recipients: Sequence[Mapping[str, Any]], settings: Mapping[str, Any], company: CompanyIdentity) -> list[dict[str, str]]:
  blockers: list[dict[str, str]] = []

  def block(code: str, message_sv: str, **extra: str) -> None:
    blockers.append({"code": code, "message_sv": message_sv, **extra})

  if year != KU31_INCOME_YEAR:
    block(
      "KU31_SCHEMA_YEAR",
      f"Filen kan skapas för inkomstår {KU31_INCOME_YEAR} (Skatteverkets schema {KU31_SCHEMA_VERSION}). "
      + f"Lämna kontrolluppgifter för {year} i Skatteverkets e-tjänst.",
    )
  if not any(r["reported"] for r in recipients):
    block("KU31_NO_RECIPIENTS", f"Ingen utdelning till fysiska personer är bokförd med betalningsdag {year}.")
  for r in recipients:
    if r["reason"] == "personnummer_missing":
      block(
        "KU31_PERSONNUMMER_MISSING",
        f"{r['name'] or 'En mottagare'} saknar personnummer. Lägg till det under Bolaget, Aktiebok (personens uppgifter) och skapa filen igen.",
        party_id=r["party_id"],
      )
  if settings.get("famansforetag") is None:
    block("KU31_FAMANS_UNANSWERED", "Svara på om bolaget är ett fåmansföretag under inkomståret (fält 061 eller 062).")
  if not (settings.get("contact_name") and settings.get("contact_phone") and settings.get("contact_email")):
    block("KU31_CONTACT_MISSING", "Ange kontaktperson med namn, telefon och e-post för filen.")
  if not company["org_number"]:
    block("KU31_PAYER_ORG_NUMBER", "Bolagets organisationsnummer saknas. Ange det under Inställningar → Företaget → Företagsuppgifter.")
  return blockers


async def load_ku31_status(ctx: OperationContext, year: int) -> dict[str, Any]:
  """`unbooked_dividends`: dividends with a betalningsdag in the year that are still only decided (not booked): not in the file."""
  of_year = [d for d in await load_dividends(ctx.session, ctx.company_id) if int(d["payment_date"][:4]) == year]
  settings = await load_ku31_settings(ctx, year) or {}
  derivation = await famans_derivation_for(ctx, year)
  totals, parties = await _year_recipients(ctx, [d for d in of_year if d["status"] in ("booked", "paid")])
  recipients = [_recipient_view(party_id, amount, parties.get(party_id)) for party_id, amount in totals.items()]
  name_key = await sv_key((r["name"] for r in recipients), ctx.session)
  recipients.sort(key=lambda r: (-r["amount"], name_key(r["name"])))
  blockers = _blockers(year, recipients, settings, await company_identity(ctx))
  return {
    "income_year": year,
    "deadline": f"{year + 1}-01-31",
    "schema_version": KU31_SCHEMA_VERSION,
    "file_supported": year == KU31_INCOME_YEAR,
    "dividends": [
      {"dividend_id": d["id"], **{field: d[field] for field in ("decided_on", "payment_date", "status", "total_amount", "origin")}} for d in of_year
    ],
    "unbooked_dividends": sum(d["status"] == "decided" for d in of_year),
    "recipients": recipients,
    "famansforetag": settings.get("famansforetag"),
    "famansforetag_derivation": derivation,
    "contact": {"name": settings.get("contact_name"), "phone": settings.get("contact_phone"), "email": settings.get("contact_email")},
    "last_generated_at": settings.get("last_generated_at"),
    "blockers": blockers,
    "ready": not blockers,
  }


async def save_ku31_settings(ctx: OperationContext, year: int, input_: Mapping[str, Any]) -> OperationOutcome:
  """The fåmansföretag answer and the contact person for a year (`input_` a Ku31SettingsBody). Fields not sent keep their value."""
  existing = await load_ku31_settings(ctx, year)
  values: dict[str, Any] = {}
  if "famansforetag" in input_:
    answer = input_["famansforetag"]
    values = {
      "famansforetag": answer,
      "famansforetag_derived": (await famans_derivation_for(ctx, year))["derived"],
      "famansforetag_confirmed_by": None if answer is None else ctx.user_id,
      "famansforetag_confirmed_at": None if answer is None else datetime.now(UTC),
    }
  for field in ("contact_name", "contact_phone", "contact_email"):
    if field in input_:
      values[field] = js_trim(input_[field] or "") or None
  if existing is None:
    await repository.insert_ku31_filing(ctx.session, ctx.company_id, year, **values)
  elif values:
    await repository.update_ku31_filing(ctx.session, ctx.company_id, year, **values)
  return OperationOutcome(ok=True, data=await load_ku31_settings(ctx, year))


async def specification_numbers(ctx: OperationContext, table: repository.SpecificationNumbers, year: int, party_ids: Sequence[str]) -> dict[str, int]:
  """Field 570 per recipient: kept per year, new recipients numbered after the highest."""
  existing = await repository.specification_numbers(ctx.session, table, ctx.company_id, year)
  missing = [id_ for id_ in party_ids if id_ not in existing]
  if not missing:
    return existing
  for number, party_id in enumerate(missing, max(existing.values(), default=0) + 1):
    # A concurrent download numbered them first: read what it wrote.
    if not await repository.insert_specification_number(ctx.session, table, ctx.company_id, year, party_id, number):
      break
  return await repository.specification_numbers(ctx.session, table, ctx.company_id, year)


def ku_recipient_identity(party_id: str, name: str, personnummer: Mapping[str, str], parties: Mapping[str, RegisterParty]) -> KuRecipientIdentity | None:
  """A recipient as a Kontrolluppgifter file (KU31, KU20) names them: the 12-digit personnummer, the name split in two and the postal
  address. None when no readable personnummer is on file."""
  number = personnummer.get(party_id)
  if not number:
    return None
  first, last = split_name(name)
  party = parties.get(party_id)
  address = party["address"] if party else None
  postal_code = address["postal_code"] if address else None
  return {
    "identity": number.replace("-", "", 1),
    "first_name": first,
    "last_name": last,
    "street": address["line1"] if address else None,
    "postal_code": None if postal_code is None else _WHITESPACE.sub("", postal_code),
    "city": address["city"] if address else None,
  }


def unreadable_personnummer(form: KuPrefix, recipient: Mapping[str, Any]) -> OperationOutcome:
  """The refusal when a recipient's personnummer does not read (KU31 or KU20)."""
  return refused(
    f"{form}_NOT_READY",
    f"{recipient['name'] or 'En mottagare'} saknar ett läsbart personnummer. Ange det igen under Bolaget, Aktiebok.",
    {"blockers": [{"code": f"{form}_PERSONNUMMER_MISSING", "party_id": recipient["party_id"]}]},
  )


def split_name(name: str) -> tuple[str | None, str | None]:
  """(first, last) from a display name: the last word is the surname. None for both when there is only one word."""
  parts = [part for part in _WHITESPACE.split(js_trim(name)) if part]
  if len(parts) < 2:
    return None, None
  return js_slice(" ".join(parts[:-1]), 50), js_slice(parts[-1], 50)


def stockholm_timestamp(now: datetime | None = None) -> str:
  """YYYY-MM-DDTHH:MM:SS in Swedish time."""
  return (now or datetime.now(UTC)).astimezone(ZoneInfo("Europe/Stockholm")).strftime("%Y-%m-%dT%H:%M:%S")


async def _stamp_generated(ctx: OperationContext, year: int) -> None:
  try:
    async with ctx.session.begin_nested():
      await repository.update_ku31_filing(ctx.session, ctx.company_id, year, last_generated_at=datetime.now(UTC), last_generated_by=ctx.user_id)
  except DBAPIError as e:
    ctx.log.warning("[bolaget] ku31 generated but not stamped", companyId=str(ctx.company_id), year=year, error=pg_error_message(e))


async def generate_ku31_file(ctx: OperationContext, year: int) -> OperationOutcome:
  """The KU31 file for a year ({filename, xml, recipients, total_reported}), for an owner or administrator only (it carries full
  personnummer). Refused while anything blocks it; the refusal lists the blockers."""
  message = "Bara ägare och administratörer kan hämta KU31-filen: den innehåller personnummer."
  forbidden: OperationOutcome | None = await require_company_admin(ctx.session, ctx.user_id, ctx.company_id, message)
  if forbidden:
    return forbidden
  status = await load_ku31_status(ctx, year)
  if not status["ready"]:
    return refused("KU31_NOT_READY", " ".join(b["message_sv"] for b in status["blockers"]), {"blockers": status["blockers"]})
  reported = [r for r in status["recipients"] if r["reported"]]
  party_ids = [r["party_id"] for r in reported]
  company = await company_identity(ctx)
  numbers = await specification_numbers(ctx, Ku31SpecificationNumber, year, party_ids)
  personnummer = await people.load_full_personnummer(ctx.session, ctx.company_id, party_ids)
  parties = await people.load_register_parties(ctx.session, ctx.company_id, party_ids)
  settings = await load_ku31_settings(ctx, year) or {}
  recipients: list[Ku31Recipient] = []
  for r in reported:
    who = ku_recipient_identity(r["party_id"], r["name"], personnummer, parties)
    if who is None:
      return unreadable_personnummer("KU31", r)
    # 0, which the file's own check refuses, for a recipient a concurrent download left without a number.
    recipients.append({"specification_number": numbers.get(r["party_id"], 0), **who, "amount": r["reported_amount"]})
  file: Ku31FileInput = {
    "income_year": year,
    "payer_org_number": company["org_number"] or "",
    "payer_name": js_slice(company["name"], 50),
    "share_name": js_slice(f"Aktier i {company['name']}", 50),
    "famansforetag": settings.get("famansforetag") is True,
    "contact": {
      "name": settings.get("contact_name") or "",
      "phone": settings.get("contact_phone") or "",
      "email": settings.get("contact_email") or "",
    },
    "created_at": stockholm_timestamp(),
    "program_name": KU31_PROGRAM_NAME,
    "recipients": recipients,
  }
  issues = validate_ku31_file(file)
  if issues:
    # Issues name the field and the specification number, never the personnummer.
    blockers = [{key: value for key, value in issue.items() if key != "message_sv"} for issue in issues]
    return refused("KU31_NOT_READY", " ".join(i["message_sv"] for i in issues), {"blockers": blockers})
  xml = build_ku31_xml(file)
  await _stamp_generated(ctx, year)
  return OperationOutcome(
    ok=True,
    data={
      "filename": f"KU31_{year}_{company['org_number']}.xml",
      "xml": xml,
      "recipients": len(recipients),
      "total_reported": sum_ore(r["amount"] for r in recipients),
    },
  )
