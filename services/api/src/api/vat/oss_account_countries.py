"""The write behind "which EU country is this OSS account for", unionsordningen (src/lib/vat/oss-account-countries.ts): one
implementation behind the dashboard route (POST /bookkeeping/accounts/oss-countries), the v1 operation accounts.oss-countries
and the MCP tool generated from it, so every door applies the rules of oss_accounts.py.

It sets two fields on kontoplan rows and nothing else: the account's name, number, VAT code and momsruta stay with
api.accounts.chart_of_accounts_service, and no verifikat changes.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict

from sqlalchemy.exc import DBAPIError

from api.accounts.ops import LedgerOperationContext, OperationOutcome, db_message, failure
from api.money import round_ore
from api.vat.oss_accounts import OssAccountKind, is_oss_account_country, is_oss_vat_rate, oss_account_kind
from api.vat.repository import OssAccountRepository


class OssAccountCountryRow(TypedDict):
  account_number: str
  account_name: str
  kind: OssAccountKind
  oss_country: str | None
  oss_vat_rate: Decimal | None


# The account numbers named in full before the rest are counted.
_TITLE_ACCOUNTS = 8


def oss_account_countries_title(account_numbers: Sequence[str]) -> str:
  """ossAccountCountriesTitle: the line a staged call is listed under: the accounts it sets, the first few by number and the rest
  as a count, so a long list never reads as the whole of it."""
  named = ", ".join(account_numbers[:_TITLE_ACCOUNTS])
  rest = len(account_numbers) - _TITLE_ACCOUNTS
  return f"OSS-land på konton: {named} och {rest} till" if rest > 0 else f"OSS-land på konton: {named}"


def _refusal(account_number: str, sv: str, en: str) -> OperationOutcome:
  return OperationOutcome(
    ok=False,
    code="VALIDATION_ERROR",
    details={"field": "accounts", "account_number": account_number, "message": en},
    message_sv=sv,
    message_en=en,
  )


def _country_refusal(number: str, kind: OssAccountKind, country: str) -> OperationOutcome:
  if kind == "vat":
    return _refusal(
      number,
      f"{country} är inte ett annat EU-land. Ange landskoden med två versaler, till exempel DE, eller EU för ett momskonto som delas av alla länder.",
      f"{country} is not another EU country. Give the two-letter code in capitals, e.g. DE, or EU for a VAT account shared by every country.",
    )
  return _refusal(
    number,
    f"{country} är inte ett annat EU-land. Ange landskoden med två versaler, till exempel DE.",
    f"{country} is not another EU country. Give the two-letter code in capitals, e.g. DE.",
  )


def _next_row(row: Mapping[str, Any], country: str | None, vat_rate: Any) -> OssAccountCountryRow | OperationOutcome:
  """The account as the call would leave it, or the refusal."""
  number = row["account_number"]
  kind = oss_account_kind(number, row["default_vat_treatment"])
  if kind is None:
    return _refusal(
      number,
      f"Konto {number} kan inte ange ett OSS-land. Det gör bara ett försäljningskonto med momskod OSS eller ett momskonto (26xx utom 2650).",
      f"Account {number} cannot name an OSS country. Only a sales account with VAT code OSS or a VAT account (26xx other than 2650) can.",
    )
  rate: Decimal | None = None
  if country is not None:
    if not is_oss_account_country(kind, country):
      return _country_refusal(number, kind, country)
    if kind == "sales" and not is_oss_vat_rate(vat_rate):
      return _refusal(
        number,
        f"Konto {number} behöver landets momssats i procent, till exempel 19 eller 25,5.",
        f"Account {number} needs the country's VAT rate in percent, e.g. 19 or 25.5.",
      )
    if kind == "vat" and vat_rate is not None:
      return _refusal(
        number,
        f"Momskonto {number} anger bara land. Momssatsen följer försäljningen momsen bokförs med.",
        f"VAT account {number} names a country only. The rate follows the sale the VAT is booked with.",
      )
    # Two decimals, as the column stores it: what is answered is what is saved.
    if vat_rate is not None:
      rate = round_ore(vat_rate)
  return {"account_number": number, "account_name": row["account_name"], "kind": kind, "oss_country": country, "oss_vat_rate": rate}


async def set_oss_account_countries(ctx: LedgerOperationContext, items: Sequence[Mapping[str, Any]], *, dry_run: bool = False) -> OperationOutcome:
  """setOssAccountCountries: says which EU country each OSS account is for, so the OSS underlag can place the verifikat booked on
  it. A sales account (VAT code OSS) takes one other EU country and that country's rate; a VAT account (26xx other than 2650)
  takes a country, or 'EU' when it is shared, and no rate. None clears the account.

  `items` are {account_number, country, vat_rate?}. The rules are checked for every account before any row is written: one account
  that cannot take what it is given refuses the whole call. A dry run runs the same checks and answers what would change."""
  numbers = [item["account_number"] for item in items]
  repeated = next((number for i, number in enumerate(numbers) if numbers.index(number) != i), None)
  if repeated is not None:
    return _refusal(repeated, f"Konto {repeated} finns med två gånger.", f"Account {repeated} is listed twice.")

  repository = OssAccountRepository(ctx.session, ctx.company_id)
  try:
    chart = {row["account_number"]: row for row in await repository.list_accounts(numbers)}
  except DBAPIError as error:
    ctx.log.exception("account fetch failed", error=db_message(error))
    return failure("UNKNOWN_ERROR", error=error)
  missing = [number for number in numbers if number not in chart]
  if missing:
    return failure("ACCOUNT_NOT_FOUND", details={"account_number": missing[0], "account_numbers": missing})

  accounts: list[OssAccountCountryRow] = []
  changes: list[OssAccountCountryRow] = []
  for item in items:
    row = chart[item["account_number"]]
    after = _next_row(row, item["country"], item.get("vat_rate"))
    if isinstance(after, OperationOutcome):
      return after
    accounts.append(after)
    if row["oss_country"] != after["oss_country"] or row["oss_vat_rate"] != after["oss_vat_rate"]:
      changes.append(after)
  unchanged = len(accounts) - len(changes)

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "changes": [
          {
            "account_number": change["account_number"],
            "account_name": change["account_name"],
            "kind": change["kind"],
            "current": {key: chart[change["account_number"]][key] for key in ("oss_country", "oss_vat_rate")},
            "next": {"oss_country": change["oss_country"], "oss_vat_rate": change["oss_vat_rate"]},
          }
          for change in changes
        ],
        "unchanged": unchanged,
      },
    )

  for change in changes:
    try:
      await repository.set_country(change["account_number"], change["oss_country"], change["oss_vat_rate"])
    except DBAPIError as error:
      ctx.log.exception("account OSS country update failed", error=db_message(error), account_number=change["account_number"])
      return failure("UNKNOWN_ERROR", error=error)

  return OperationOutcome(ok=True, data={"accounts": accounts, "updated": len(changes), "unchanged": unchanged})
