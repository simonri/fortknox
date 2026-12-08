"""Three closed-and-carried fiscal years of books for report equivalence tests, per legal form: the port of Accounted's
tests/fixtures/report-books.ts. The rows are Accounted's (string ids such as 'co-books' and 'je-001', as rows for its
tests/ledger-fake-db.ts); a test that seeds them into Postgres maps the ids itself.

Each year opens from an IB entry (opening_balance_entry_id), sells, collects, pays costs and öre fees, settles VAT,
books depreciation as a year_end entry that is NOT the resultatavslut, carries a reversed voucher with its storno, and
ends with the resultatavslut into the form's closing account (linked as closing_entry_id). The next year's IB entry
carries every balance account, the year's result moved to the carry account where the form has one. 2023 and 2024 are
closed; 2025 has its resultatavslut booked but is still open.

IB line ids run in DESCENDING account order, so a report that keeps the IB entry's line order is told apart from one
that sorts by account. Amounts are Decimal; the rows equal the TS's (pinned by
services/api/src/api/tests/parity/platform/test_parity_test_fixtures.py).
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.money import js_round2

BOOKS_COMPANY_ID = "co-books"

type BooksForm = Literal["aktiebolag", "enskild_firma", "ekonomisk_forening"]
type LedgerRow = dict[str, Any]
type Line = tuple[str, Decimal, Decimal]


@dataclass(frozen=True)
class _FormShape:
  # Bound or owner equity booked in the first IB, account -> credit amount.
  capital: dict[str, Decimal]
  closing: str
  carry: str | None
  # Owner withdrawal booked each year (enskild firma only).
  withdrawal: str | None


_SHAPES: dict[str, _FormShape] = {
  "aktiebolag": _FormShape({"2081": Decimal(25000)}, "2099", "2098", None),
  "enskild_firma": _FormShape({"2010": Decimal(25000)}, "2010", None, "2013"),
  "ekonomisk_forening": _FormShape({"2083": Decimal(20000), "2084": Decimal(5000)}, "2099", "2098", None),
}

_ACCOUNT_NAMES: dict[str, str] = {
  "1220": "Inventarier och verktyg",
  "1229": "Ackumulerade avskrivningar på inventarier och verktyg",
  "1510": "Kundfordringar",
  "1630": "Avräkning för skatter och avgifter (skattekonto)",
  "1930": "Företagskonto / affärskonto",
  "2010": "Eget kapital",
  "2013": "Övriga egna uttag",
  "2081": "Aktiekapital",
  "2083": "Medlemsinsatser",
  "2084": "Förlagsinsatser",
  "2091": "Balanserad vinst eller förlust",
  "2098": "Vinst eller förlust från föregående år",
  "2099": "Årets resultat",
  "2611": "Utgående moms på försäljning inom Sverige, 25 %",
  "2641": "Debiterad ingående moms",
  "2650": "Redovisningskonto för moms",
  "3001": "Försäljning inom Sverige, 25 % moms",
  "5010": "Lokalhyra",
  "6110": "Kontorsmateriel",
  "6570": "Bankkostnader",
  "7832": "Avskrivningar på inventarier och verktyg",
}


@dataclass(frozen=True)
class _Year:
  id: str
  name: str
  start: str
  end: str
  closed: bool


_YEARS = (
  _Year("fp-2023", "2023", "2023-01-01", "2023-12-31", True),
  _Year("fp-2024", "2024", "2024-01-01", "2024-12-31", True),
  _Year("fp-2025", "2025", "2025-01-01", "2025-12-31", False),
)

_ZERO = Decimal(0)


def _line(account: str, debit: Decimal | int | str, credit: Decimal | int | str) -> Line:
  return (account, Decimal(debit), Decimal(credit))


def report_books(form: BooksForm, *, prior_year_vouchers: int = 0) -> dict[str, list[LedgerRow]]:
  """The books, per table. `prior_year_vouchers` adds small vouchers in 2024 (the year before the current one), to
  measure scaling."""
  shape = _SHAPES[form]
  periods: list[LedgerRow] = []
  entries: list[LedgerRow] = []
  lines: list[LedgerRow] = []
  entry_seq = 0
  line_seq = 0

  def book(period: _Year, entry_date: str, description: str, entry_lines: list[Line], extra: LedgerRow | None = None, line_ids: list[str] | None = None) -> str:
    nonlocal entry_seq, line_seq
    entry_seq += 1
    entry_id = f"je-{entry_seq:03d}"
    entries.append(
      {
        "id": entry_id,
        "company_id": BOOKS_COMPANY_ID,
        "fiscal_period_id": period.id,
        "entry_date": entry_date,
        "description": description,
        "voucher_series": "A",
        "voucher_number": entry_seq,
        "status": "posted",
        "source_type": "manual",
        "reverses_id": None,
        "correction_of_id": None,
        "created_at": f"{entry_date}T12:00:00Z",
        **(extra or {}),
      }
    )
    for index, (account, debit, credit) in enumerate(entry_lines):
      line_seq += 1
      lines.append(
        {
          "id": line_ids[index] if line_ids is not None and index < len(line_ids) else f"jl-{line_seq:04d}",
          "journal_entry_id": entry_id,
          "company_id": BOOKS_COMPANY_ID,
          "account_number": account,
          "debit_amount": debit,
          "credit_amount": credit,
          "line_description": None,
          "dimensions": {},
        }
      )
    return entry_id

  def net_of(entry_ids: set[str]) -> dict[str, Decimal]:
    """Net (debit - credit) per account over the given entries, öre-exact."""
    net: dict[str, Decimal] = {}
    for line in lines:
      if line["journal_entry_id"] not in entry_ids:
        continue
      account = line["account_number"]
      net[account] = js_round2(net.get(account, _ZERO) + line["debit_amount"] - line["credit_amount"])
    return net

  # First IB: the capital paid in, on the bank account (net, debit positive).
  carried: dict[str, Decimal] = {"1930": Decimal(25000), **{account: -amount for account, amount in shape.capital.items()}}

  for index, year in enumerate(_YEARS):
    # IB entry: one line per carried balance, plus a 1630 pair that nets to zero (a balance read as IB whose net is
    # 0 kr).
    ib_lines = [_line(account, net if net > 0 else 0, -net if net < 0 else 0) for account, net in carried.items() if net != 0]
    ib_lines += [_line("1630", 100, 0), _line("1630", 0, 100)]
    ib_lines.sort(key=lambda line: line[0])
    ib_ids = [f"jl-ib-{year.name}-{len(ib_lines) - i:02d}" for i in range(len(ib_lines))]
    ib_id = book(year, year.start, f"Ingående balans {year.name}", ib_lines, {"source_type": "opening_balance"}, ib_ids)

    k = index + 1
    ids: set[str] = set()

    def add(entry_id: str, ids: set[str] = ids) -> str:
      ids.add(entry_id)
      return entry_id

    add(book(year, f"{year.name}-02-10", "Försäljning", [_line("1510", 12500 * k, 0), _line("3001", 0, 10000 * k), _line("2611", 0, 2500 * k)]))
    add(book(year, f"{year.name}-03-10", "Inbetalning", [_line("1930", 12500 * k, 0), _line("1510", 0, 12500 * k)]))
    add(book(year, f"{year.name}-04-01", "Hyra", [_line("5010", 3000, 0), _line("2641", 750, 0), _line("1930", 0, 3750)]))
    add(book(year, f"{year.name}-04-02", "Bankavgift", [_line("6570", "0.1", 0), _line("1930", 0, "0.1")]))
    add(book(year, f"{year.name}-04-03", "Bankavgift", [_line("6570", "0.2", 0), _line("1930", 0, "0.2")]))
    add(book(year, f"{year.name}-05-05", "Bankavgift", [_line("6570", "123.45", 0), _line("1930", 0, "123.45")]))
    if index == 0:
      add(book(year, "2023-06-01", "Inköp dator", [_line("1220", 5000, 0), _line("1930", 0, 5000)]))
    if index == 1:
      for _ in range(prior_year_vouchers):
        add(book(year, "2024-10-01", "Småinköp", [_line("6110", 10, 0), _line("1930", 0, 10)]))
    if shape.withdrawal:
      add(book(year, f"{year.name}-07-01", "Eget uttag", [_line(shape.withdrawal, 1000, 0), _line("1930", 0, 1000)]))
    # A voucher reversed by storno: both stay in the year, netting to zero.
    reversed_id = add(book(year, f"{year.name}-08-01", "Kontorsmateriel", [_line("6110", 200, 0), _line("1930", 0, 200)], {"status": "reversed"}))
    add(book(year, f"{year.name}-08-02", "Makulering", [_line("1930", 200, 0), _line("6110", 0, 200)], {"reverses_id": reversed_id}))
    vat = net_of(ids)
    add(
      book(
        year,
        f"{year.name}-09-12",
        "Momsredovisning",
        [
          _line("2611", -vat.get("2611", _ZERO), 0),
          _line("2641", 0, vat.get("2641", _ZERO)),
          _line("2650", 0, js_round2(-vat.get("2611", _ZERO) - vat.get("2641", _ZERO))),
        ],
      )
    )
    # Depreciation: a year_end entry that is not the resultatavslut.
    add(book(year, year.end, "Avskrivning", [_line("7832", 1000, 0), _line("1229", 0, 1000)], {"source_type": "year_end"}))

    # Resultatavslut: every result account against the closing account.
    result = net_of(ids)
    closing_lines: list[Line] = []
    total = _ZERO
    for account, net in sorted(result.items()):
      if account[0] < "3" or net == 0:
        continue
      closing_lines.append(_line(account, -net if net < 0 else 0, net if net > 0 else 0))
      total = js_round2(total + net)
    closing_lines.append(_line(shape.closing, total if total > 0 else 0, -total if total < 0 else 0))
    closing_id = add(book(year, year.end, f"Årsbokslut {year.name}", closing_lines, {"source_type": "year_end"}))

    periods.append(
      {
        "id": year.id,
        "company_id": BOOKS_COMPANY_ID,
        "name": year.name,
        "period_start": year.start,
        "period_end": year.end,
        "previous_period_id": None if index == 0 else _YEARS[index - 1].id,
        "opening_balance_entry_id": ib_id,
        "closing_entry_id": closing_id,
        "is_closed": year.closed,
        "closed_externally": False,
        "locked_at": f"{int(year.name) + 1}-03-01T00:00:00Z" if year.closed else None,
      }
    )

    # Next IB: this year's closing balances, the result moved to the carry.
    following = dict(carried)
    for account, net in net_of(ids).items():
      following[account] = js_round2(following.get(account, _ZERO) + net)
    for account, net in list(following.items()):
      if account[0] >= "3":
        del following[account]
      elif shape.carry and account == shape.closing:
        following[shape.carry] = js_round2(following.get(shape.carry, _ZERO) + net)
        del following[account]
    carried = following

  chart: list[LedgerRow] = [
    {
      "id": f"acc-{account}",
      "company_id": BOOKS_COMPANY_ID,
      "account_number": account,
      "account_name": name,
      "account_class": int(account[0]),
      "is_active": True,
      "sru_code": "7410" if account[0] == "3" else None,
    }
    for account, name in _ACCOUNT_NAMES.items()
  ]

  return {
    "fiscal_periods": periods,
    "journal_entries": entries,
    "journal_entry_lines": lines,
    "chart_of_accounts": chart,
    "companies": [{"id": BOOKS_COMPANY_ID, "entity_type": form, "accounting_framework": "k2"}],
    "company_settings": [
      {
        "company_id": BOOKS_COMPANY_ID,
        "company_name": "Bokföringsexempel",
        "org_number": "5566778899",
        "registered_office": "Sundsvall",
        "city": "Sundsvall",
        "entity_type": form,
        "aktiekapital": Decimal(25000) if form == "aktiebolag" else None,
        "antal_aktier": 250 if form == "aktiebolag" else None,
      }
    ],
    "arsredovisning_narratives": [{"company_id": BOOKS_COMPANY_ID, "fiscal_period_id": "fp-2025", "agm_date": "2026-04-15"}],
  }
