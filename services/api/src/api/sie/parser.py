"""The SIE file parser (parseSIEFile, moveRepeatedVoucherNumbersLast and addObjectBalanceIssues of
src/lib/import/sie-parser.ts, https://sie.se/format/). Types 1-4: 4 has every verifikat, 1 only the year's closing balances.

A ParsedSIEFile is a dict under its TS keys: a verifikat's and a line's dates are dates, amounts Decimal, and a key the TS
left undefined is absent. A damaged record is reported and skipped, never read as zero, so a preview can always show the
file; what refuses it is api.sie.file_validation and api.sie.job_validation."""

import math
import re
from collections.abc import Callable, Iterable, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Final, Literal

from api.accounts.account_classifier import js_parse_int
from api.bookkeeping.validate_period_duration import exceeds_fiscal_year_cap, months_between
from api.common.js_error import js_trim
from api.common.js_number import js_parse_float
from api.common.js_regex import js_re
from api.dimensions.carry import DEFAULT_ACCUMULATING_DIMENSIONS
from api.money import from_double, round_ore_double, to_double
from api.salary.js_format import js_to_fixed
from api.sie.effective_balances import format_voucher_ref, get_effective_object_opening_balances, is_balance_sheet_account
from api.sie.object_balances import describe_object_balance_plan, plan_object_balances

type Severity = Literal["error", "warning", "info"]
type Record = dict[str, Any]
type ObjectTotals = dict[tuple[str, str, str], float]

_TOKEN: Final = re.compile(r"""\\.|[ \t]+|["{}\\]|[^ \t"{}\\]+""", re.DOTALL)
_ESCAPED: Final = re.compile(r'\\(["\\])')
_AMOUNT: Final = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_BUDGET_MONTH: Final = re.compile(r"([0-9]{4})(0[1-9]|1[0-2])")
_LINE_BREAK: Final = re.compile(r"\r?\n")

_BALANCES: Final = {"IB": "openingBalances", "UB": "closingBalances", "RES": "resultBalances"}
_OBJECT_BALANCES: Final = {"OIB": "objectOpeningBalances", "OUB": "objectClosingBalances"}
_SILENTLY_SKIPPED: Final = frozenset({"KSUMMA", "BKOD", "TAXAR", "OMFATTN", "PSALDO"})

_REPEATED_REFS_NAMED: Final = 10
"""How many repeated numbers the preview's warning names."""


def split_sie_line(line: str) -> list[str]:
  """splitSIELine: the fields of a record, separated by spaces or tabs (Bollbok writes tabs). A quoted text and a braced
  object list are one field each, their quotes and braces kept."""
  fields: list[str] = []
  current = ""
  in_quotes = False
  depth = 0
  for token in _TOKEN.findall(line):
    if token == '"' and depth == 0:
      in_quotes = not in_quotes
    elif token == "{" and not in_quotes:
      depth += 1
    elif token == "}" and not in_quotes:
      depth = max(0, depth - 1)
    elif token[0] in " \t" and not in_quotes and depth == 0:
      if current:
        fields.append(current)
        current = ""
      continue
    current += token
  if current:
    fields.append(current)
  return fields


def unquote(field: str) -> str:
  """parseStringField: the value without its quotes, `\\"` and `\\\\` unescaped as the export writes them."""
  if field.startswith('"') and field.endswith('"'):
    return _ESCAPED.sub(r"\1", field[1:-1])
  return field


def _number(field: str) -> float:
  value = js_parse_float(unquote(field).replace(",", ".", 1))
  return 0.0 if math.isnan(value) else value


def _day(text: str) -> date | None:
  """parseSIEDate: YYYYMMDD, None for a day that does not exist."""
  if len(text) != 8:
    return None
  year, month, day = js_parse_int(text[:4]), js_parse_int(text[4:6]), js_parse_int(text[6:])
  # JavaScript's Date reads the years 0-99 as 1900-1999, so no such day survives the TS's check either.
  if year is None or month is None or day is None or year < 100:
    return None
  try:
    return date(year, month, day)
  except ValueError:
    return None


def _iso_day(text: str) -> str | None:
  """parseSIEDateString."""
  return None if _day(text) is None else f"{text[:4]}-{text[4:6]}-{text[6:]}"


def double_sum(amounts: Iterable[Decimal]) -> float:
  """As `reduce` adds them: Python's sum() of floats compensates its rounding."""
  total = 0.0
  for amount in amounts:
    total += to_double(amount)
  return total


def voucher_total(voucher: Record) -> float:
  return double_sum(line["amount"] for line in voucher["lines"])


def move_repeated_voucher_numbers_last(vouchers: list[Record]) -> list[str]:
  """moveRepeatedVoucherNumbersLast (crm#1653): every verifikat whose series and number an earlier one used moves to the end,
  in place, marked `numberRepeated`; their references are returned ("A762").

  journal_import_source_owned_idx keeps (series, source number) unique per year, so a repeat is no source key, like
  `numberOmitted`. As the last of its series it takes the next free number there and no other verifikat's moves. Without a
  series there is no source key to collide."""
  seen: set[tuple[str, int]] = set()
  kept: list[Record] = []
  repeated: list[Record] = []
  for voucher in vouchers:
    key = (js_trim(voucher["series"]), voucher["number"])
    if voucher.get("numberOmitted") or not key[0]:
      kept.append(voucher)
    elif key in seen:
      repeated.append({**voucher, "numberRepeated": True})
    else:
      seen.add(key)
      kept.append(voucher)
  if repeated:
    vouchers[:] = [*kept, *repeated]
  return [f"{js_trim(voucher['series'])}{voucher['number']}" for voucher in repeated]


class _Reader:
  """One pass over the records. `_fields` is the record being read, `_tag` its label and `_line` its line number."""

  def __init__(self) -> None:
    # SIE: without #SIETYP the file is type 1.
    self.header: Record = {
      "sieType": 1,
      **dict.fromkeys(("flagga", "program", "programVersion", "generatedDate", "format", "companyName", "orgNumber", "address")),
      "fiscalYears": [],
      "currency": "SEK",
      "kontoPlanType": None,
    }
    self.records: dict[str, list[Record]] = {
      key: []
      for key in (
        *("accounts", "openingBalances", "closingBalances", "resultBalances", "objectOpeningBalances", "objectClosingBalances"),
        *("periodBudgets", "vouchers", "dimensions", "dimensionValues"),
      )
    }
    self.issues: list[Record] = []
    self._accounts: dict[str, Record] = {}
    self._voucher: Record | None = None
    self._rtrans: tuple[Record, int] | None = None
    self._fields: list[str] = []
    self._tag = ""
    self._line = 0

  # ── Fields ───────────────────────────────────────────────────────

  def _raw(self, index: int) -> str:
    return self._fields[index] if index < len(self._fields) else ""

  def _text(self, index: int) -> str:
    return unquote(self._raw(index))

  def _int(self, index: int) -> int | None:
    return js_parse_int(self._text(index))

  def issue(self, severity: Severity, message: str, tag: str | None = None, line: int = 0, **details: Any) -> None:
    self.issues.append({"severity": severity, "line": line, "message": message, **({"tag": tag} if tag is not None else {}), **details})

  def _report(self, severity: Severity, message: str, **details: Any) -> None:
    self.issue(severity, message, self._tag, self._line, **details)

  def _amount(self, index: int, account: str | None, **of_year: int | None) -> Decimal | None:
    """parseAmountField: the whole field as a finite number, with a decimal comma or point; None after reporting it. `of_year` is a
    balance record's yearIndex, None when it is no number."""
    cleaned = js_trim(self._text(index)).replace(",", ".", 1)
    amount = float(cleaned) if _AMOUNT.fullmatch(cleaned) else math.nan
    if math.isfinite(amount):
      return from_double(amount)
    message = f"Ogiltigt belopp i #{self._tag}: raden hoppas över" if cleaned else f"Belopp saknas i #{self._tag}: raden hoppas över"
    self._report("warning", message, code="invalid_amount", **({} if account is None else {"account": account}), **of_year)
    return None

  def _quantity(self, index: int) -> Record:
    return {"quantity": _number(self._raw(index))} if self._raw(index) else {}

  def _objects(self, raw: str) -> dict[str, str]:
    """parseObjectList: `{1 "KS01" 6 "P001"}` as object codes by dimension number ("01" is "1"), in the numbers' order."""
    parts = split_sie_line(js_trim(raw.removeprefix("{").removesuffix("}")))
    if len(parts) % 2:
      self.issue("warning", f"Objektlista med udda antal fält ignoreras delvis: {raw}", "TRANS", self._line)
    objects: dict[int, str] = {}
    for number, value in zip(parts[::2], parts[1::2], strict=False):
      dim_no, code = js_parse_int(unquote(number)), js_trim(unquote(value))
      if dim_no is None or dim_no < 1 or not code:
        self.issue("warning", f"Ogiltigt objektpar i objektlista: {unquote(number)} {code}", "TRANS", self._line)
      else:
        objects[dim_no] = code
    return {str(dim_no): objects[dim_no] for dim_no in sorted(objects)}

  # ── Lines ────────────────────────────────────────────────────────

  def read(self, number: int, line: str) -> None:
    self._line = number
    if line == "}":
      self._close_voucher()
    elif line.startswith("#"):
      self._fields = split_sie_line(line)
      self._tag = self._fields[0][1:].upper()
      if self._tag != "TRANS":
        self._report_missing_twin()
      handler = _HANDLERS.get(self._tag)
      if handler is not None:
        handler(self)
      elif self._tag not in _SILENTLY_SKIPPED:
        self._report("info", f"Okänd tagg: #{self._tag}, ignoreras")

  def _close_voucher(self) -> None:
    self._report_missing_twin()
    voucher, self._voucher = self._voucher, None
    if voucher is None:
      return
    vouchers = self.records["vouchers"]
    total = voucher_total(voucher)
    if abs(total) > 0.01:
      reference = format_voucher_ref(voucher, len(vouchers) + 1)
      self.issue("error", f"Verifikation {reference} balanserar inte (differens: {js_to_fixed(total, 2)} kr)", "VER", self._line)
    vouchers.append(voucher)

  def _report_missing_twin(self) -> None:
    """SIE 4B: an #RTRANS is followed at once by an identical #TRANS, the twin older readers use. The final state is the
    #TRANS rows alone, so a line without its twin would be lost silently."""
    if self._rtrans is None:
      return
    line, number = self._rtrans
    self._rtrans = None
    self.issue(
      "warning",
      f"#RTRANS {line['account']} {js_to_fixed(to_double(line['amount']), 2)} följs inte av en identisk #TRANS-rad: "
      + "rättelseraden ingår inte i verifikatets slutliga rader",
      "RTRANS",
      number,
    )

  # ── Records ──────────────────────────────────────────────────────

  def _flagga(self) -> None:
    self.header["flagga"] = js_parse_int(self._raw(1)) or 0

  def _sie_type(self) -> None:
    sie_type = js_parse_int(self._raw(1))
    if sie_type not in (1, 2, 3, 4):
      self._report("warning", f"Okänd SIE-typ: {self._raw(1) or 'undefined'}. Filen tolkas som SIE4.")
      sie_type = 4
    self.header["sieType"] = sie_type

  def _program(self) -> None:
    self.header |= {"program": self._text(1), "programVersion": self._text(2)}

  def _generated(self) -> None:
    if self._raw(1):
      self.header["generatedDate"] = _iso_day(self._raw(1))

  def _format(self) -> None:
    self.header["format"] = self._text(1)

  def _org_number(self) -> None:
    self.header["orgNumber"] = self._text(1)

  def _company_name(self) -> None:
    self.header["companyName"] = self._text(1)

  def _address(self) -> None:
    self.header["address"] = ", ".join(map(unquote, self._fields[1:5]))

  def _currency(self) -> None:
    self.header["currency"] = self._text(1) or "SEK"

  def _chart_type(self) -> None:
    self.header["kontoPlanType"] = self._text(1)

  def _fiscal_year(self) -> None:
    """#RAR yearIndex start end. A malformed one is skipped whichever year it names. A span over the 18 months of BFL 3 kap.
    is kept: the import's own refusal of the current year needs its dates."""
    index, start, end = js_parse_int(self._raw(1)), _iso_day(self._raw(2)), _iso_day(self._raw(3))
    if index is None:
      return self._report("warning", f'Ogiltigt årsindex i #RAR: "{self._raw(1)}"')
    if start is None or end is None:
      return self._report("warning", "Invalid fiscal year dates")
    if end < start:
      return self._report("warning", f"Räkenskapsårets slutdatum ({end}) ligger före startdatumet ({start}) i #RAR {index}")
    if exceeds_fiscal_year_cap(start, end):
      self._report(
        "warning",
        f"Räkenskapsåret i #RAR {index} ({start} till {end}) omfattar {months_between(start, end)} månader: "
        + "ett räkenskapsår får vara högst 18 månader (BFL 3 kap.)",
      )
    self.header["fiscalYears"].append({"yearIndex": index, "start": start, "end": end})

  def _account(self) -> None:
    number, name = self._raw(1), self._text(2)
    if number and name:
      self.add_account(number, name)
    else:
      self._report("warning", "Invalid account definition")

  def add_account(self, number: str, name: str) -> None:
    account = {"number": number, "name": name}
    self.records["accounts"].append(account)
    self._accounts.setdefault(number, account)

  def _sru(self) -> None:
    """#SRU: account code. The last row counts: one without a code clears an earlier code."""
    if account := self._accounts.get(self._raw(1)):
      account.pop("sruCode", None)
      if code := self._raw(2):
        account["sruCode"] = code

  def _account_type(self) -> None:
    if account := self._accounts.get(self._raw(1)):
      account["accountType"] = self._text(2)

  def _balance(self) -> None:
    """#IB, #UB, #RES: yearIndex account amount [quantity]."""
    index, account = js_parse_int(self._raw(1)), self._raw(2)
    amount = self._amount(3, account or None, yearIndex=index)
    if amount is not None and account:
      self.records[_BALANCES[self._tag]].append({"yearIndex": index, "account": account, "amount": amount, **self._quantity(4)})

  def _object_balance(self) -> None:
    """#OIB, #OUB: yearIndex account {dimension "code"} amount [quantity] (issue #3313). The import decides which dimensions
    carry into the opening balance."""
    index, account, objects = self._int(1), self._text(2), self._raw(3)
    if index is None or not account or not objects.startswith("{"):
      return self._report("warning", f"Ogiltig objektbalansrad (#{self._tag}): raden hoppas över")
    amount = self._amount(4, account, yearIndex=index)
    if amount is None:
      return None
    pairs = list(self._objects(objects).items())
    if len(pairs) != 1:
      return self._report("warning", f'#{self._tag} {account} ska ange exakt ett objekt ({{dimension "kod"}}): raden hoppas över')
    [(dim_no, code)] = pairs
    row = {"yearIndex": index, "account": account, "dimNo": dim_no, "code": code, "amount": amount, **self._quantity(5)}
    self.records[_OBJECT_BALANCES[self._tag]].append(row)

  def _budget(self) -> None:
    """#PBUDGET yearIndex period account {objects} amount [quantity]: the month's budgeted change. Only the budget import
    reads it. The object list is compulsory, but a writer that leaves it out still gets its amount read."""
    index, month, account = self._int(1), _BUDGET_MONTH.fullmatch(js_trim(self._text(2))), js_trim(self._text(3))
    if index is None or month is None or not account:
      return self._report("warning", "Ogiltig budgetrad (#PBUDGET): raden hoppas över")
    has_objects = self._raw(4).startswith("{")
    objects = self._objects(self._raw(4)) if has_objects else {}
    at = 5 if has_objects else 4
    amount = self._amount(at, account, yearIndex=index)
    if amount is None:
      return None
    row = {"yearIndex": index, "month": f"{month[1]}-{month[2]}", "account": account, "amount": amount, "line": self._line}
    self.records["periodBudgets"].append({**row, **({"dimensions": objects} if objects else {}), **self._quantity(at + 1)})

  def _voucher_start(self) -> None:
    """#VER series number date "description" [regdate] [signature]. In a SIE 4I file the series and the number may be blank,
    for the receiving system to assign: `numberOmitted` marks the placeholder 0, so nothing takes it for a source number."""
    number = self._text(2)
    parsed_number, day = (0 if number == "" else js_parse_int(number)), _day(self._text(3))
    if parsed_number is None or day is None:
      return self._report("error", "Ogiltig verifikationsdefinition: nummer eller datum kunde inte tolkas")
    registered = _day(self._text(5))
    self._voucher = {
      "series": self._text(1),
      "number": parsed_number,
      **({"numberOmitted": True} if number == "" else {}),
      "date": day,
      "description": self._text(4),
      "lines": [],
      **({"registrationDate": registered} if registered else {}),
      **({"signature": self._text(6)} if self._raw(6) else {}),
    }

  def _transaction(self) -> None:
    """#TRANS is the verifikat's final state. #BTRANS is a line struck in the source system after posting and #RTRANS one a
    rättelse added, which an identical #TRANS repeats: booking all three would count twice (#63), so they are kept aside as
    `corrections`, for the rättelselogg (#2427)."""
    if self._voucher is None:
      return self._report("error", f"#{self._tag} utanför verifikationsblock (#VER): filen kan vara skadad")
    line = self._transaction_line()
    if line is None:
      return None
    if self._tag != "TRANS":
      corrections = self._voucher.setdefault("corrections", {"struck": [], "added": []})
      corrections["struck" if self._tag == "BTRANS" else "added"].append(line)
      if self._tag == "RTRANS":
        self._rtrans = (line, self._line)
      return None
    if self._rtrans is not None:
      twin, _ = self._rtrans
      if twin["account"] == line["account"] and abs(to_double(twin["amount"]) - to_double(line["amount"])) < 0.005:
        self._rtrans = None
      else:
        self._report_missing_twin()
    self._voucher["lines"].append(line)

  def _transaction_line(self) -> Record | None:
    """parseTransactionLine: account {objects} amount [date] [description] [quantity] [signature]."""
    account = self._text(1)
    has_objects = self._raw(2).startswith("{")
    at = 3 if has_objects else 2
    amount = self._amount(at, account)
    if amount is None:
      return None
    line: Record = {"account": account, "amount": amount}
    if has_objects and (objects := self._objects(self._raw(2))):
      line["dimensions"] = objects
    if day := _day(self._text(at + 1)):
      line["date"] = day
    if self._raw(at + 2):
      line["description"] = self._text(at + 2)
    line |= self._quantity(at + 3)
    if self._raw(at + 4):
      line["signature"] = self._text(at + 4)
    return line

  def _dimension(self) -> None:
    number = self._int(1)
    if number is None or number < 1:
      return self._report("warning", "Ogiltig dimensionsdefinition: numret kunde inte tolkas")
    self.records["dimensions"].append({"sieDimNo": number, "name": self._text(2)})

  def _sub_dimension(self) -> None:
    number, parent = self._int(1), self._int(3)
    if number is None or number < 1 or parent is None or parent < 1:
      return self._report("warning", "Ogiltig underdimension: nummer eller överdimension kunde inte tolkas")
    self.records["dimensions"].append({"sieDimNo": number, "name": self._text(2), "parentSieDimNo": parent})

  def _object(self) -> None:
    number, code = self._int(1), js_trim(self._text(2))
    if number is None or number < 1 or not code:
      return self._report("warning", "Ogiltigt objekt: dimension eller kod kunde inte tolkas")
    self.records["dimensionValues"].append({"sieDimNo": number, "code": code, "name": self._text(3) or code})


_HANDLERS: Final[dict[str, Callable[[_Reader], None]]] = {
  "FLAGGA": _Reader._flagga,
  "FORMAT": _Reader._format,
  "SIETYP": _Reader._sie_type,
  "PROGRAM": _Reader._program,
  "GEN": _Reader._generated,
  "ORGNR": _Reader._org_number,
  "FNAMN": _Reader._company_name,
  "ADRESS": _Reader._address,
  "VALUTA": _Reader._currency,
  "KPTYP": _Reader._chart_type,
  "RAR": _Reader._fiscal_year,
  "KONTO": _Reader._account,
  "SRU": _Reader._sru,
  "KTYP": _Reader._account_type,
  **dict.fromkeys(_BALANCES, _Reader._balance),
  **dict.fromkeys(_OBJECT_BALANCES, _Reader._object_balance),
  "PBUDGET": _Reader._budget,
  "VER": _Reader._voucher_start,
  **dict.fromkeys(("TRANS", "RTRANS", "BTRANS"), _Reader._transaction),
  "DIM": _Reader._dimension,
  "UNDERDIM": _Reader._sub_dimension,
  "OBJEKT": _Reader._object,
}


def parse_sie_file(content: str) -> dict[str, Any]:
  """parseSIEFile."""
  lines = _LINE_BREAK.split(content)
  reader = _Reader()
  for number, line in enumerate(lines, 1):
    reader.read(number, js_trim(line))
  records = reader.records

  undefined = _undefined_accounts(records)
  _report_repeated_numbers(reader)
  for account in undefined:
    reader.add_account(account, "")
    reader.issue("info", f"Account {account} added from transaction data (not in #KONTO)")
  _report_unread_records(reader, lines, "IB", "openingBalances", "ingående saldon")
  _report_unread_records(reader, lines, "VER", "vouchers", "verifikationer")

  tagged = sum(1 for voucher in records["vouchers"] for line in voucher["lines"] if line.get("dimensions"))
  if records["dimensions"] or records["dimensionValues"] or tagged:
    reader.issue("info", f"Filen innehåller dimensionsdata (kostnadsställen/projekt): {tagged} taggade rader, dimensionerna följer med importen", "DIM")
  if budgets := len(records["periodBudgets"]):
    reader.issue(
      "info",
      f"Filen innehåller {budgets} budgetrader (#PBUDGET). De ingår inte i bokföringen: läs in filen under Budget, Importera, för att få med budgeten.",
      "PBUDGET",
    )

  year: Record = next((year for year in reader.header["fiscalYears"] if year["yearIndex"] == 0), {})
  parsed = {
    "header": reader.header,
    **records,
    "issues": reader.issues,
    "stats": {
      "totalAccounts": len(records["accounts"]),
      "totalVouchers": len(records["vouchers"]),
      "totalTransactionLines": sum(len(voucher["lines"]) for voucher in records["vouchers"]),
      "fiscalYearStart": year.get("start"),
      "fiscalYearEnd": year.get("end"),
    },
  }
  _report_object_balances(reader, parsed)
  return parsed


def _undefined_accounts(records: dict[str, list[Record]]) -> list[str]:
  """The accounts on balances and verifikat without a #KONTO. An object balance adds none: it only splits the opening balance
  of an account the file has."""
  defined = {account["number"] for account in records["accounts"]}
  used = [row["account"] for key in _BALANCES.values() for row in records[key]]
  used += [line["account"] for voucher in records["vouchers"] for line in voucher["lines"]]
  return [account for account in dict.fromkeys(used) if account and account not in defined]


def _report_repeated_numbers(reader: _Reader) -> None:
  """SIE 4B wants a number once per series, but both verifikat are bookkeeping the balances need."""
  repeated = move_repeated_voucher_numbers_last(reader.records["vouchers"])
  if repeated:
    more = f" med flera ({len(repeated)} totalt)" if len(repeated) > _REPEATED_REFS_NAMED else ""
    reader.issue(
      "warning",
      f"Filen använder samma verifikationsnummer två gånger: {', '.join(repeated[:_REPEATED_REFS_NAMED])}{more}. Båda verifikationerna bokförs: "
      + "den senare får nästa lediga nummer sist i sin serie, och ingen annan verifikations nummer flyttas.",
      "VER",
    )


def _report_unread_records(reader: _Reader, lines: Sequence[str], tag: str, key: str, what: str) -> None:
  """A file whose records were all swallowed (a separator or an encoding misread) must not look empty. Said only when no
  record's own error names the cause."""
  label = js_re(rf"^\s*#{tag}\b")
  count = sum(1 for line in lines if label.match(line))
  if count and not reader.records[key] and not any(issue["severity"] == "error" and issue.get("tag") == tag for issue in reader.issues):
    message = f"{count} #{tag}-rader hittades men inga {what} kunde tolkas: kontrollera fältavskiljare och teckenkodning"
    reader.issue("warning", message, tag)


def _report_object_balances(reader: _Reader, parsed: Record) -> None:
  """addObjectBalanceIssues (issue #3313): what the split of the opening balance will do with the file's #OIB/#OUB, and
  whether #OUB 0 is the opening object balance plus the year's tagged lines. A preview has no company, so projekt (dimension
  6) is taken to accumulate, as SIE has it; the import reads the company's registry."""
  effective = get_effective_object_opening_balances(parsed)
  if effective.rows:
    plan = plan_object_balances(effective.rows, DEFAULT_ACCUMULATING_DIMENSIONS)
    for told in describe_object_balance_plan(plan, "prior_oub" if effective.source == "prior_year_oub" else "oib"):
      reader.issue("warning" if told["severity"] == "warning" else "info", told["message"], "OIB")
  elif effective.source == "none":
    unused = sum(1 for balance in parsed["objectOpeningBalances"] if balance["yearIndex"] == 0)
    if unused:
      message = f"{unused} objektbalanser (#OIB) används inte: filen har ingen ingående balans per konto (#IB) att fördela per objekt"
      reader.issue("info", message, "OIB")
  if effective.source != "none":
    _report_object_closing(reader, parsed, effective.rows)


def _report_object_closing(reader: _Reader, parsed: Record, opening: list[Record]) -> None:
  closing = [balance for balance in parsed["objectClosingBalances"] if balance["yearIndex"] == 0]
  closing = [balance for balance in closing if is_balance_sheet_account(balance["account"])]
  if not closing or not parsed["vouchers"]:
    return

  def add(totals: ObjectTotals, account: str, dim_no: str, code: str, amount: Decimal) -> None:
    key = (account, dim_no, code)
    totals[key] = round_ore_double(totals.get(key, 0.0) + to_double(amount))

  expected: ObjectTotals = {}
  actual: ObjectTotals = {}
  for balance in opening:
    if is_balance_sheet_account(balance["account"]):
      add(expected, balance["account"], balance["dimNo"], balance["code"], balance["amount"])
  for balance in closing:
    add(actual, balance["account"], balance["dimNo"], balance["code"], balance["amount"])
  for voucher in parsed["vouchers"]:
    for line in voucher["lines"]:
      if is_balance_sheet_account(line["account"]):
        for dim_no, code in line.get("dimensions", {}).items():
          add(expected, line["account"], dim_no, code, line["amount"])

  differing = [key for key in {**expected, **actual} if abs(round_ore_double(expected.get(key, 0.0) - actual.get(key, 0.0))) >= 0.01]
  if differing:
    sample = ", ".join(f'konto {account} objekt {dim_no} "{code}"' for account, dim_no, code in differing[:3])
    reader.issue(
      "warning",
      f"{len(differing)} objekt har en utgående balans (#OUB) som inte stämmer med ingående balans (#OIB) plus årets taggade transaktioner "
      + f"i filen ({sample}): kontrollera exporten",
      "OUB",
    )
