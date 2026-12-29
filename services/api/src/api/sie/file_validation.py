"""What the preview refuses and warns about in a parsed SIE file (validateSIEFile of src/lib/import/sie-parser.ts)."""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.dates import today_iso_stockholm
from api.salary.js_format import js_to_fixed
from api.sie.effective_balances import format_voucher_ref, get_effective_opening_balances, is_balance_sheet_account
from api.sie.file_currency import sie_currency_refusal
from api.sie.parser import double_sum, voucher_total

_LOST_CHARACTER = "\ufffd"


def _first(values: Sequence[str], shown: int) -> str:
  more = f" och {len(values) - shown} till" if len(values) > shown else ""
  return f"{', '.join(values[:shown])}{more}"


def validate_sie_file(parsed: Mapping[str, Any], *, import_opening_balances: bool = True) -> dict[str, Any]:
  """validateSIEFile: {valid, errors, warnings}. Without `import_opening_balances` no opening balance is booked (crm#1294), so
  what the import does with it is left unsaid."""
  header = parsed["header"]
  errors: list[str] = []
  warnings: list[str] = []

  if refusal := sie_currency_refusal(header):
    errors.append(refusal)
  if header.get("flagga") == 1:
    warnings.append("Filen är markerad som redan importerad (#FLAGGA 1). Kontrollera att den inte redan har importerats i ett annat system.")
  if not header.get("sieType"):
    errors.append("SIE-typ saknas (#SIETYP). Filen kanske inte är en giltig SIE-fil: kontrollera att du exporterat i rätt format.")
  if not header.get("companyName"):
    warnings.append("Företagsnamn saknas (#FNAMN): vanligtvis ofarligt men bör kontrolleras")
  if not header.get("fiscalYears"):
    errors.append(
      "Inget räkenskapsår definierat (#RAR). Filen saknar information om vilken period bokföringen gäller: "
      + "kontrollera att exporten inkluderar räkenskapsårsdata."
    )
  if not parsed["accounts"]:
    warnings.append("Inga konton hittades (#KONTO). Om filen bara innehåller saldon (SIE1) är detta normalt.")
  if (chart := header.get("kontoPlanType")) and not _is_bas_chart(chart):
    warnings.append(f'Kontoplanstyp "{chart}" är inte BAS-baserad. Automatisk kontomappning kan bli felaktig: granska alla mappningar manuellt i nästa steg.')

  unbalanced = _unbalanced_vouchers(parsed)
  if unbalanced:
    errors.append(
      f"{len(unbalanced)} verifikation(er) balanserar inte (debet ≠ kredit): {_first(unbalanced, 5)}. "
      + "Kontrollera att exporten från källsystemet är komplett."
    )
  undefined = _undefined_accounts(parsed)
  if undefined:
    warnings.append(
      f"{len(undefined)} konto(n) används i verifikationer men definieras inte i #KONTO: {_first(undefined, 10)}. Kontona skapas automatiskt vid import."
    )
  if import_opening_balances:
    warnings += _opening_balance_warnings(parsed)
  warnings += _untransferred_result(parsed)
  warnings += _lost_characters(parsed)

  for issue in parsed["issues"]:
    if issue["severity"] in ("error", "warning"):
      (errors if issue["severity"] == "error" else warnings).append(f"Line {issue['line']}: {issue['message']}")
  return {"valid": not errors, "errors": errors, "warnings": warnings}


def _is_bas_chart(chart: str) -> bool:
  """EUBAS97 is one of the four values SIE 4B lists, and the one every BAS 2xxx chart goes under."""
  return chart.upper().startswith("BAS") or chart.upper() in ("EUBAS97", "EUBAS", "EU-BAS")


def _unbalanced_vouchers(parsed: Mapping[str, Any]) -> list[str]:
  totals = ((ordinal, voucher, voucher_total(voucher)) for ordinal, voucher in enumerate(parsed["vouchers"], 1))
  return [
    f"{format_voucher_ref(voucher, ordinal)} ({voucher['date'].isoformat()}, diff: {js_to_fixed(total, 2)} kr)"
    for ordinal, voucher, total in totals
    if abs(total) > 0.01
  ]


def _undefined_accounts(parsed: Mapping[str, Any]) -> list[str]:
  """None after parse_sie_file, which adds them; a file merged or built another way may have them."""
  defined = {account["number"] for account in parsed["accounts"]}
  used = [balance["account"] for key in ("openingBalances", "closingBalances", "resultBalances") for balance in parsed[key]]
  used += [line["account"] for voucher in parsed["vouchers"] for line in voucher["lines"]]
  return [account for account in dict.fromkeys(used) if account not in defined]


def _opening_balance_warnings(parsed: Mapping[str, Any]) -> list[str]:
  """On the balances the import books, so a file without #IB 0 (issue #675) is told too. There is no company here, so the
  text says equity rather than the form's result-closing account; the import's result names the account."""
  effective = get_effective_opening_balances(parsed)
  warnings = []
  if effective["derivedFromPriorYearUB"]:
    warnings.append("Filen saknar ingående balanser (#IB) för aktuellt räkenskapsår: de härleds från föregående års utgående balans (#UB -1) vid import.")
  total = double_sum(balance["amount"] for balance in effective["balances"])
  if abs(total) > 0.01:
    warnings.append(
      f"Ingående balanser balanserar inte (differens: {js_to_fixed(total, 2)} kr). "
      + "En automatisk justeringspost mot eget kapital (företagsformens konto för årets resultat) skapas vid import."
    )
  return warnings


def _untransferred_result(parsed: Mapping[str, Any]) -> list[str]:
  """A year that has ended whose verifikat leave an amount on the result accounts was never closed to equity. The years after
  open on balance sheet accounts alone, so it would stay a difference in every balansräkning that follows."""
  year = next((year for year in parsed["header"]["fiscalYears"] if year["yearIndex"] == 0), None)
  if year is None or not year["end"] or year["end"] >= today_iso_stockholm():
    return []
  residual = 0.0
  for voucher in parsed["vouchers"]:
    residual += double_sum(line["amount"] for line in voucher["lines"] if not is_balance_sheet_account(line["account"]))
  if abs(residual) <= 0.01:
    return []
  return [
    f"Räkenskapsåret är avslutat men filen saknar omföring av årets resultat ({js_to_fixed(abs(residual), 2)} kr ligger kvar på resultatkonton). "
    + "Året efter öppnar ändå med resultatet i eget kapital."
  ]


def _lost_characters(parsed: Mapping[str, Any]) -> list[str]:
  """U+FFFD in a verifikat's texts: the source system lost the character when it wrote the file, and no decoding brings it
  back."""
  count = sum(
    1
    for voucher in parsed["vouchers"]
    if _LOST_CHARACTER in voucher["description"] or any(_LOST_CHARACTER in (line.get("description") or "") for line in voucher["lines"])
  )
  if not count:
    return []
  which = "1 verifikation har" if count == 1 else f"{count} verifikationer har"
  return [
    f"{which} tecken som saknas redan i filen (visas som {_LOST_CHARACTER}, oftast å, ä eller ö). Texterna importeras som de står "
    + "och kan inte återskapas vid import: exportera om filen från källsystemet om de ska bli hela."
  ]
