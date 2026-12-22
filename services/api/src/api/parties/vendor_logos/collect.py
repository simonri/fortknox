"""The domains worth an icon: every vendor the curated lists know, and every vendor a company's last year names by a
website, by its supplier record or by the documents it sent (port of src/lib/vendor-logos/collect.ts). Worker only: it
reads across companies in raw SQL; what leaves here is a set of brand domains, never a company, a name or a row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, today_iso_stockholm
from api.parties.directory_seed import DIRECTORY_SEED
from api.parties.vendor_logos.aliases import curated_domains
from api.parties.vendor_logos.domain import registrable_domain
from api.parties.vendor_logos.excluded import is_excluded_domain
from api.parties.vendor_logos.resolve import resolve_vendor_domain

COLLECT_WINDOW_DAYS = 365

# The patterns a bank text must match to be read for a host at all: a dot and a common TLD prefix. The database filters
# on them, so a year of transactions arrives as the few rows that write a website, not as every row. "%.co%" covers .com
# and .cloud, "%.de%" covers .dev.
# fmt: off
_HOST_LIKE = [f"%.{tld}%" for tld in (
  "se", "co", "io", "ai", "app", "net", "nu", "de", "org", "eu", "no", "dk", "fi", "uk", "nl", "me", "tv", "info",
  "shop", "store", "tech", "so", "sh",
)]
# fmt: on

# Rows per read of the collection.
COLLECT_PAGE = 1000

# Days of bank rows per read. The bank-text filter is a pattern match on every row the read covers, so a read covers a
# bounded slice of the year, found by the date index, never the year: a read over the whole year scanned every
# transaction of every company once per page, and a page passed Accounted's 8 s statement timeout.
COLLECT_BANK_WINDOW_DAYS = 14

type Row = dict[str, Any]


async def read_after_id(page: Callable[[str | None], Awaitable[list[Row]]]) -> list[Row]:
  """Every row of a read, COLLECT_PAGE at a time, each page starting after the last id of the one before (keyset): a late
  page costs what the first does. OFFSET paging re-read every earlier row on every page."""
  rows: list[Row] = []
  after_id: str | None = None
  while True:
    batch = await page(after_id)
    rows.extend(batch)
    if len(batch) < COLLECT_PAGE:
      return rows
    last = batch[-1].get("id")
    # A full page with no id to continue after would ask for the same page for ever.
    if not last or last == after_id:
      raise RuntimeError("vendor logos collect: a full page gave no id to continue after")
    after_id = last


def bank_windows(since_date: str, today: str) -> list[tuple[str, str | None]]:
  """The bank-row windows from `since_date`, COLLECT_BANK_WINDOW_DAYS each, as [from, to) pairs; the last is open, so a row
  dated after today is read as well."""
  windows: list[tuple[str, str | None]] = []
  start = since_date
  while (end := add_days_iso(start, COLLECT_BANK_WINDOW_DAYS)) <= today:
    windows.append((start, end))
    start = end
  return [*windows, (start, None)]


def static_domains() -> list[str]:
  """The curated domains and the directory seed's, minus the excluded ones."""
  seed = (registrable_domain(entry.logo_domain) for entry in DIRECTORY_SEED)
  return sorted({d for d in (*curated_domains(), *seed) if d and not is_excluded_domain(d)})


@dataclass(frozen=True, slots=True)
class CollectCounts:
  """How many rows of each kind were read."""

  suppliers: int
  documents: int
  transactions: int


async def _read_all(session: AsyncSession, columns: str, source: str, params: Row) -> list[Row]:
  """Every row of `SELECT columns FROM source`, by id. `columns` and `source` come from this file only."""

  async def page(after_id: str | None) -> list[Row]:
    keyset = " AND id > CAST(CAST(:after_id AS text) AS uuid)" if after_id else ""
    result = await session.execute(
      text(f"SELECT CAST(id AS text) AS id, {columns} FROM {source}{keyset} ORDER BY {source.split()[0]}.id LIMIT :page"),
      {**params, "page": COLLECT_PAGE, **({"after_id": after_id} if after_id else {})},
    )
    return [dict(r) for r in result.mappings()]

  return await read_after_id(page)


async def collect_candidate_domains(session: AsyncSession, now: datetime | None = None) -> tuple[set[str], CollectCounts]:
  """Every domain the last year's vendors resolve to, with how many rows of each kind were read."""
  now = now or datetime.now(UTC)
  since_ts = now - timedelta(days=COLLECT_WINDOW_DAYS)
  today = today_iso_stockholm(now)
  since_date = add_days_iso(today, -COLLECT_WINDOW_DAYS)
  domains: set[str] = set()

  def add(name: str | None, *, texts: tuple[str | None, ...] = (), email: str | None = None) -> None:
    if resolved := resolve_vendor_domain(name, texts=texts, emails=(email,)):
      domains.add(resolved.domain)

  suppliers = await _read_all(session, "name, email", "suppliers WHERE email IS NOT NULL AND updated_at >= :since", {"since": since_ts})
  for s in suppliers:
    add(s["name"], email=s["email"])

  documents = await _read_all(
    session, "email_from, extracted_data->'supplier'->>'name' AS supplier_name", "invoice_inbox_items WHERE created_at >= :since", {"since": since_ts}
  )
  for d in documents:
    add(d["supplier_name"], email=d["email_from"])

  transactions: dict[str, Row] = {}
  for start, end in bank_windows(since_date, today):
    for column in ("description", "merchant_name"):
      until = " AND date < CAST(CAST(:to AS text) AS date)" if end else ""
      rows = await _read_all(
        session,
        "merchant_name, description",
        f"transactions WHERE date >= CAST(CAST(:from AS text) AS date){until} AND {column} ILIKE ANY(:patterns)",
        {"from": start, "patterns": _HOST_LIKE, **({"to": end} if end else {})},
      )
      transactions.update((t["id"], t) for t in rows)
  for t in transactions.values():
    add(t["merchant_name"], texts=(t["description"],))

  domains.update(static_domains())
  return domains, CollectCounts(len(suppliers), len(documents), len(transactions))
