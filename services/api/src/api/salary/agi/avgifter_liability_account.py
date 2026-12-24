"""Which account a company carries its arbetsgivaravgifter liability on (port of
src/lib/salary/agi/avgifter-liability-account.ts).

BAS offers two for the same liability: 2731 Avräkning lagstadgade sociala avgifter, what the salary module credits
(SALARY_ACCOUNTS AVGIFTER_LIABILITY), and the group account 2730 Lagstadgade sociala avgifter och särskild löneskatt,
what many other payroll systems book and what their SIE files bring in. swedish-payroll (references/bas-7xxx.md): use
2731 or 2730 consistently, never both in one company. So when Skatteverket draws the avgifter from the skattekonto, the
draw must clear the account the liability was booked on; clearing the other one leaves 2730 and 2731 with opposite
balances that are only right in sum (issue #1870, accounted#68).
"""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_months_iso
from api.logging import Logger
from api.money import round_ore
from api.salary.account_mapping import SALARY_ACCOUNTS
from api.salary.rows import attempt, db_message

log: Logger = structlog.get_logger("salary/agi/avgifter-liability-account")

AVGIFTER_LIABILITY_GROUP_ACCOUNT = "2730"

# The two accounts the liability can sit on: the salary module's first.
AVGIFTER_LIABILITY_ACCOUNTS: tuple[str, ...] = (SALARY_ACCOUNTS["AVGIFTER_LIABILITY"], AVGIFTER_LIABILITY_GROUP_ACCOUNT)

# How far back the latest liability booking is looked for. A month's avgifter are drawn the month after (SFL 62 kap.
# 3 §), and a company that pays one salary a year still has it inside thirteen months.
_LOOKBACK_MONTHS = 13

# The newest verifikat read: a month carries about one credit and one draw.
_LOOKBACK_ENTRIES = 50

_ENTRIES_SQL = """
  SELECT to_char(je.entry_date, 'YYYY-MM-DD') AS entry_date,
         array_agg(l.account_number) AS accounts, array_agg(l.debit_amount) AS debits, array_agg(l.credit_amount) AS credits
    FROM journal_entries je
    JOIN journal_entry_lines l ON l.journal_entry_id = je.id AND l.account_number = ANY(CAST(:accounts AS text[]))
   WHERE je.company_id = :c
     AND je.status = 'posted'
     AND je.source_type NOT IN ('system', 'storno')
     AND je.entry_date <= CAST(CAST(:cutoff AS text) AS date)
     AND je.entry_date >= CAST(CAST(:since AS text) AS date)
   GROUP BY je.id
   ORDER BY je.entry_date DESC
   LIMIT :limit
"""


def _credited_liability_account(lines: Iterable[Mapping[str, Any]]) -> str | None:
  """The liability account one verifikat leaves the liability on: the one account it nets a credit to. A salary or
  avgifter booking credits one; a move between the two (an omföring) credits the account it moves the liability to.
  None when it is no liability booking: it only debits (a draw or a payment), or it credits both (an ingående balans
  that carries both), which says nothing about which one the company uses."""
  net_credit: dict[str, Decimal] = {}
  for line in lines:
    account = line["account_number"]
    if account in AVGIFTER_LIABILITY_ACCOUNTS:
      net_credit[account] = net_credit.get(account, Decimal(0)) + Decimal(str(line["credit_amount"] or 0)) - Decimal(str(line["debit_amount"] or 0))
  credited = [account for account, net in net_credit.items() if round_ore(net) > 0]
  return credited[0] if len(credited) == 1 else None


def pick_avgifter_liability_account(entries: Sequence[Mapping[str, Any]]) -> str | None:
  """The account of the newest liability booking among `entries` ({entry_date, lines}, newest first). None when none
  credits the liability, or when the newest date holds bookings on both accounts: no single answer, so the caller keeps
  its own account. Pure."""
  newest_date: str | None = None
  found: set[str] = set()
  for entry in entries:
    if newest_date is not None and entry["entry_date"] != newest_date:
      break
    account = _credited_liability_account(entry["lines"] or [])
    if account is None:
      continue
    newest_date = entry["entry_date"]
    found.add(account)
  return next(iter(found)) if len(found) == 1 else None


async def find_avgifter_liability_account(session: AsyncSession, company_id: Any, cutoff_date: str) -> str | None:
  """The account the company's own avgifter liability was last booked on, on or before `cutoff_date`: 2731 after a
  salary run here, 2730 when the company's payroll (or the SIE history it brought) books the group account. The ingående
  balans counts (it carries last year's liability into the first draw of the year). Skattekonto verifikat (source_type
  system) and storno entries are left out: neither books the liability, and the skattekonto's own earlier draws must not
  vote for the account they were booked on.

  None when nothing within the lookback credits either account, or on a failed read: the caller keeps its default."""
  read = await attempt(
    session,
    _ENTRIES_SQL,
    {
      "accounts": list(AVGIFTER_LIABILITY_ACCOUNTS),
      "c": company_id,
      "cutoff": cutoff_date,
      "since": add_months_iso(cutoff_date, -_LOOKBACK_MONTHS),
      "limit": _LOOKBACK_ENTRIES,
    },
  )
  if read.error is not None:
    log.warning("avgifter liability account read failed", companyId=str(company_id), cutoffDate=cutoff_date, error=db_message(read.error))
    return None
  return pick_avgifter_liability_account(
    [
      {
        "entry_date": row["entry_date"],
        "lines": [
          {"account_number": account, "debit_amount": debit, "credit_amount": credit}
          for account, debit, credit in zip(row["accounts"], row["debits"], row["credits"], strict=True)
        ],
      }
      for row in read.rows
    ]
  )
