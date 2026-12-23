"""Booking-time half of the ledger coverage rule (port of src/lib/bookkeeping/feed-row-coverage.ts): a feed row on a day
the books already hold is refused by categorize and bulk book. The coverage itself is ledger_coverage, the rule the
backfill floor uses (through ledger_covered_through), so both doors share one definition.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import ledger_coverage
from api.bookkeeping.ledger_coverage import CoveringVoucher, LedgerCoverageSource

FEED_CONNECTOR_IMPORT_SOURCES: tuple[str, ...] = ("stripe",)
"""transactions.import_source of the cursor-based feed connectors whose rows land in the bank inbox and are booked through
categorize and bulk book: Stripe. Shopify, WooCommerce and Zettle orders are booked from the Orders page, not through these
doors. A bank row from a bank connection, a bank file or a manual entry is never a feed row: its account (1930) carries
every kind of payment, so a hand-entered voucher on it says nothing about which days are booked."""


def is_feed_connector_row(row: Mapping[str, Any]) -> bool:
  return row.get("import_source") in FEED_CONNECTOR_IMPORT_SOURCES


class CoveredFeedRows(TypedDict):
  """The feed rows on one settlement account that the booking doors refuse: their days are already in the books. The shape
  the refusal's details carry, so every door and every message states the same facts."""

  settlement_account: str
  covered_through: str
  """The last day the books already hold on that account."""
  covered_by: LedgerCoverageSource
  """What holds it (ledger_coverage)."""
  covering_voucher: NotRequired[CoveringVoucher]
  """The hand-entered verifikat dated covered_through, when covered_by is manual_voucher."""
  transaction_ids: list[str]
  """The covered rows, earliest day first."""


class Bilingual(TypedDict):
  sv: str
  en: str


async def covered_feed_rows(
  session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]], settlement_account_of: Callable[[str], str | None]
) -> list[CoveredFeedRows]:
  """coveredFeedRows: every feed-connector row ({id, date, import_source}) whose day the books already hold, per settlement
  account; empty when none is. Rows that are not feed rows are never read for. One coverage read per settlement account:
  from the earliest feed row's day, the latest covered day L covers every row dated on or before L."""
  by_account: dict[str, list[tuple[str, str]]] = {}
  for row in rows:
    if not is_feed_connector_row(row):
      continue
    account = settlement_account_of(row["id"])
    if not account:
      continue
    by_account.setdefault(account, []).append((str(row["date"])[:10], row["id"]))
  covered: list[CoveredFeedRows] = []
  for settlement_account, days in by_account.items():
    days.sort(key=lambda day_and_id: day_and_id[0])
    coverage = await ledger_coverage.ledger_coverage(session, company_id, [settlement_account], days[0][0])
    if coverage is None:
      continue
    ids = [transaction_id for day, transaction_id in days if day <= coverage.through]
    if not ids:
      continue
    found: CoveredFeedRows = {
      "settlement_account": settlement_account,
      "covered_through": coverage.through,
      "covered_by": coverage.source,
      "transaction_ids": ids,
    }
    if coverage.voucher:
      found["covering_voucher"] = coverage.voucher
    covered.append(found)
  return covered


def covered_day_reason(covered: CoveredFeedRows) -> Bilingual:
  """coveredDayReason: what holds the days and through which day, so nobody probes day by day for the boundary or blames a
  verifikat that did not set it."""
  account, day = covered["settlement_account"], covered["covered_through"]
  if covered["covered_by"] == "manual_voucher":
    voucher = covered.get("covering_voucher")
    label = f" ({voucher['voucher_label']})" if voucher else ""
    return {
      "sv": f"Konto {account} har ett manuellt verifikat daterat {day}{label}. "
      + "Transaktioner som hämtats till kontot räknas som redan bokförda till och med den dagen.",
      "en": f"Account {account} has a hand-entered verifikat dated {day}{label}. "
      + "Feed rows on the account count as already booked up to and including that day.",
    }
  return {
    "sv": f"Bokföringen du importerade från ditt förra program når till och med {day} (dess sista verifikat). "
    + f"Transaktioner som hämtats till konto {account} räknas som redan bokförda där till och med den dagen.",
    "en": f"The ledger imported from the previous system reaches {day} (its last imported verifikat, on any account). "
    + f"Feed rows on account {account} count as already booked there up to and including that day.",
  }


def covered_day_message(covered: Sequence[CoveredFeedRows], row_count: int) -> Bilingual:
  """coveredDayMessage: the refusal's sentence for a person, at both booking doors: the reason per settlement account, how
  many of the `row_count` rows asked for it stops, and the two ways out the registry sentence names."""
  count = sum(len(c["transaction_ids"]) for c in covered)
  rest = row_count - count
  parts = [covered_day_reason(c) for c in covered]
  if row_count == 1:
    parts.append(
      {
        "sv": "Det gäller den här raden. Länka den till verifikatet som innehåller den eller ignorera den, i stället för att bokföra den igen.",
        "en": "That holds for this row. Link it to the verifikat that holds it or ignore it instead of booking it again.",
      }
    )
  else:
    parts.append(
      {
        "sv": f"Det gäller {f'{count} av {row_count} rader' if rest > 0 else 'alla rader'} i urvalet. "
        + "Länka dem till verifikatet som innehåller dem eller ignorera dem, i stället för att skapa ett nytt samlingsverifikat.",
        "en": f"That holds for {f'{count} of the {row_count} selected rows' if rest > 0 else 'every selected row'}. "
        + "Link them to the verifikat that holds them or ignore them instead of creating a new samlingsverifikat.",
      }
    )
  if rest > 0:
    parts.append(
      {
        "sv": f"De övriga {rest} berörs inte och kan bokföras för sig.",
        "en": f"The other {rest} are not affected and can be booked on their own.",
      }
    )
  return {"sv": " ".join(p["sv"] for p in parts), "en": " ".join(p["en"] for p in parts)}
