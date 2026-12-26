"""Linking skattekonto rows to the verifikat that books them (src/lib/skatteverket/skattekonto-link.ts), for the reconciliation, the
dashboard routes, the v1 API and MCP alike.

A link pairs rows with ONE verifikat whose movement on the skattekonto account (1630, or 2012 for an enskild firma that runs it there)
they settle on the expected side: a positive amount is money into the skattekonto, a debit. A summarised verifikat, one year-end voucher
for many events, is settled by no group of rows; rows are linked to it only on the caller's explicit `allow_remainder`, and what it books
beyond them stays on the ledger side of the reconciliation (crm#1043).

Only skattekonto_transactions.journal_entry_id is written, never the verifikat, so linking is allowed in locked periods."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.db_error import db_error
from api.common.format import format_currency
from api.money import round_ore
from api.reconciliation import db
from api.reconciliation.db import num
from api.reconciliation.skattekonto_ledger_plan import to_ore

type SkattekontoLinkErrorCode = Literal[
  "TRANSACTION_NOT_FOUND",
  "ALREADY_BOOKED",
  "ROW_IGNORED",
  "ENTRY_NOT_FOUND",
  "ENTRY_ALREADY_LINKED",
  "INVALID_CANDIDATE",
  # A row goes the opposite way to everything the verifikat books on the account: no remainder makes it one event.
  "WRONG_DIRECTION",
  "NOT_LINKED",
  "LINK_RACE",
  # Bank rows on the account-keyed surface: the row's verifikat is its booking, not a link.
  "LINK_IS_BOOKING",
]


class SkattekontoLinkError(Exception):
  """A refused link. `linked_row_ids`: with ENTRY_ALREADY_LINKED, the rows that hold the verifikat, so the caller can name or unlink
  them. reconciliation's bank paths raise it too."""

  def __init__(self, message: str, code: SkattekontoLinkErrorCode, linked_row_ids: list[str] | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.linked_row_ids = linked_row_ids


def error_text(err: Exception) -> str:
  """The error's own message, without the statement a driver error carries."""
  return pg_error_message(err) if isinstance(err, DBAPIError) else str(err)


LINKED_ROWS_READ_FAILED = "Det gick inte att läsa vilka skattekontohändelser som redan är kopplade till verifikatet. Försök igen."
"""A failed read is never "none linked": a verifikat another row already explains would then be linked twice (accounted#58)."""

_PARTIAL_NEEDS_POSTED = "Bara ett bokfört verifikat kan kopplas med ett återstående belopp."
"""A draft can still change."""

_MAX_GROUP_ROWS = 50
_MAX_NAMED_LINKED_ROWS = 5

type SettleVia = Literal["line", "entry_total", "lines", "partial"]
type Lines = Sequence[Mapping[str, Any]] | None

# Beyond these the exact line assignment is not attempted.
MAX_ASSIGN_EVENTS = 12
MAX_ASSIGN_LINES = 20


@dataclass(frozen=True, slots=True)
class Settles:
  """`via`: which rule held, None when none did."""

  via: SettleVia | None = None

  @property
  def ok(self) -> bool:
    return self.via is not None


def _line_ore(line: Mapping[str, Any]) -> tuple[int, int]:
  return to_ore(num(line["debit_amount"])), to_ore(num(line["credit_amount"]))


def entry_settles_amount(lines: Lines, belopp: Decimal, account: str) -> Settles:
  """One line of the account equals the amount on its side, or the entry's lines on the account net to it (a manual voucher that
  split the movement over two lines)."""
  signed = to_ore(round_ore(belopp))
  on_account = [_line_ore(line) for line in lines or [] if line["account_number"] == account]
  if not on_account:
    return Settles()
  expected = (signed, 0) if belopp > 0 else (0, -signed)
  if expected in on_account:
    return Settles("line")
  if len(on_account) > 1 and sum(debit - credit for debit, credit in on_account) == signed:
    return Settles("entry_total")
  return Settles()


def _assigns_to_lines(lines: Lines, belopps: Sequence[Decimal], account: str) -> bool:
  """Can the events be split into groups that each sum exactly to a line of the account of their own, using every event and every
  line? Full coverage keeps the reconciliation whole: the linked rows then sum to the entry's net on the account."""
  line_ore = [net for debit, credit in (_line_ore(line) for line in lines or [] if line["account_number"] == account) if (net := debit - credit)]
  events = [to_ore(belopp) for belopp in belopps]
  if not line_ore or not events or 0 in events:
    return False
  if len(events) > MAX_ASSIGN_EVENTS or len(line_ore) > MAX_ASSIGN_LINES or len(events) < len(line_ore) or sum(events) != sum(line_ore):
    return False
  # Largest first prunes fastest; the remaining capacity shrinks toward 0.
  ordered = sorted(events, key=abs, reverse=True)
  remaining = list(line_ore)

  def place(index: int) -> bool:
    if index == len(ordered):
      return not any(remaining)
    event = ordered[index]
    tried: set[int] = set()
    for position, capacity in enumerate(remaining):
      if capacity == 0 or (capacity > 0) != (event > 0) or abs(event) > abs(capacity) or capacity in tried:
        continue
      tried.add(capacity)
      remaining[position] = capacity - event
      if place(index + 1):
        return True
      remaining[position] = capacity
    return False

  return place(0)


def _readable(amounts: Sequence[Decimal]) -> bool:
  return all(amount.is_finite() for amount in amounts)


def group_settles_entry(lines: Lines, belopps: Sequence[Decimal], account: str) -> Settles:
  """Do these rows together settle the entry's movement on the account, exactly to the öre? One row: entry_settles_amount. Several:
  their sum settles it the same way, or every row maps onto lines of its own (a payment and the debit it paid in one voucher)."""
  if not belopps or not _readable(belopps):
    return Settles()
  if len(belopps) == 1:
    return entry_settles_amount(lines, belopps[0], account)
  total = round_ore(sum(belopps, Decimal(0)))
  if total != 0:
    by_sum = entry_settles_amount(lines, total, account)
    if by_sum.ok:
      return by_sum
  return Settles("lines") if _assigns_to_lines(lines, belopps, account) else Settles()


def skattekonto_entry_net(lines: Lines, account: str) -> dict[str, Any]:
  """{net, has_line}: the entry's debit minus credit on the account, and whether it moves the account at all."""
  on_account = [_line_ore(line) for line in lines or [] if line["account_number"] == account]
  return {"net": Decimal(sum(debit - credit for debit, credit in on_account)) / 100, "has_line": any(debit or credit for debit, credit in on_account)}


def _missing_side(lines: Lines, new_amounts: Sequence[Decimal], account: str) -> Literal["debit", "credit"] | None:
  """The side a new row needs and the entry books nothing on. A verifikat with lines on both sides takes rows of both signs."""
  on_account = [_line_ore(line) for line in lines or [] if line["account_number"] == account]
  if not sum(debit for debit, _ in on_account) and any(amount.is_finite() and amount > 0 for amount in new_amounts):
    return "debit"
  if not sum(credit for _, credit in on_account) and any(amount.is_finite() and amount < 0 for amount in new_amounts):
    return "credit"
  return None


def evaluate_skattekonto_link(
  lines: Lines, linked_amounts: Sequence[Any], new_amounts: Sequence[Any], *, allow_remainder: bool = False, account: str
) -> dict[str, Any]:
  """May `new_amounts` be linked to an entry that already carries `linked_amounts`? {ok, via, remainder, reason, missing_side?}.

  Yes when the whole group settles it. Never when a new row goes the opposite way to everything the entry books on the account
  ('wrong_direction', crm#1846). Otherwise only with `allow_remainder`, on an entry that moves the account at all: `via` 'partial'.
  Such a link hides nothing: the same amount leaves both sides of the reconciliation. `remainder` is what the entry then holds on the
  account beyond every linked row, in ledger sign (NaN with an unreadable amount). Pure, so the dry run judges as the live link does."""
  linked, new = [num(amount) for amount in linked_amounts], [num(amount) for amount in new_amounts]
  entry = skattekonto_entry_net(lines, account)
  remainder = round_ore(entry["net"] - sum(linked + new, Decimal(0)))
  settles = group_settles_entry(lines, linked + new, account) if new else Settles()
  if settles.ok:
    return {"ok": True, "via": settles.via, "remainder": remainder, "reason": None}
  if not entry["has_line"]:
    return {"ok": False, "via": None, "remainder": remainder, "reason": "no_account_line"}
  missing_side = _missing_side(lines, new, account)
  if missing_side:
    return {"ok": False, "via": None, "remainder": remainder, "reason": "wrong_direction", "missing_side": missing_side}
  if allow_remainder and new and _readable(linked + new):
    return {"ok": True, "via": "partial", "remainder": remainder, "reason": None}
  return {"ok": False, "via": None, "remainder": remainder, "reason": "not_settled"}


def _kr(amount: Any) -> str:
  return format_currency(amount, "SEK", minimum_fraction_digits=2)


def _and_more(ids: Sequence[str]) -> str:
  rest = len(ids) - _MAX_NAMED_LINKED_ROWS
  return f"{', '.join(ids[:_MAX_NAMED_LINKED_ROWS])}{f' och {rest} till' if rest > 0 else ''}"


def skattekonto_link_refusal(
  evaluation: Mapping[str, Any],
  *,
  entry_net: Any,
  rows_total: Any,
  row_count: int,
  already_linked: int,
  linked_total: Decimal | None = None,
  linked_ids: Sequence[str] = (),
  account: str,
) -> dict[str, Any]:
  """{message, code} for rows that do not settle the verifikat: both sums and the way out. `linked_total` and `linked_ids`: the rows
  already on it, when the caller read them. An unreadable amount leaves the sums out."""
  readable = evaluation["remainder"].is_finite()
  remainder = _kr(evaluation["remainder"])
  one = row_count <= 1
  if evaluation["reason"] == "no_account_line":
    return {"message": f"Verifikatet har ingen rad på {account} och kan inte kopplas till en händelse på skattekontot.", "code": "INVALID_CANDIDATE"}
  if evaluation["reason"] == "wrong_direction":
    row_way, books, wanted = ("in på", "kredit", "debet") if evaluation["missing_side"] == "debit" else ("ut från", "debet", "kredit")
    rows = "händelsen" if one else "minst en av de valda händelserna"
    message = " ".join(
      [
        f"Riktningen stämmer inte: {rows} är ett belopp {row_way} skattekontot ({wanted} {account}), men verifikatet bokför bara {books} på {account}.",
        f"Verifikatet har {_kr(entry_net)} på {account} och {'händelsen' if one else 'händelserna'} är {_kr(rows_total)}.",
        # No offer to link with a remainder: the flag cannot turn the pair around.
        "Det är inte samma händelse, och allow_remainder ändrar inte det.",
        f"Koppla i stället mot ett verifikat som bokför {wanted} på {account}",
        '(de öppna verifikaten finns under "I bokföringen, saknas hos Skatteverket"), eller bokför händelsen om den saknas i bokföringen.',
      ]
    )
    return {"message": message, "code": "WRONG_DIRECTION"}
  summarised = (
    "Är det ett samlingsverifikat som täcker fler händelser kan du koppla ändå med allow_remainder:"
    + f' {remainder} står då kvar på verifikatet under "I bokföringen, saknas hos Skatteverket".'
  )
  if already_linked:
    parts = ["Verifikatet är redan kopplat till en annan skattekonto-transaktion."]
    if linked_total is not None and linked_total.is_finite():
      held = "händelser är kopplade" if already_linked > 1 else "händelse är kopplad"
      parts.append(f"{already_linked} {held} till det, sammanlagt {_kr(linked_total)}{f' ({_and_more(linked_ids)})' if linked_ids else ''}.")
    if readable:
      parts.append(f"Verifikatet har {_kr(entry_net)} på {account} och {'den valda händelsen' if one else 'de valda händelserna'} är {_kr(rows_total)}.")
    if linked_total is not None and round_ore(num(entry_net) - linked_total) == 0:
      parts.append(
        "Inget står kvar på verifikatet att koppla mot. Är den befintliga kopplingen fel, koppla bort den händelsen först (reconcile_unmatch med "
        + "händelsens id) och koppla sedan om. Annars hör de valda händelserna till ett annat verifikat, eller är dubbletter av de redan kopplade."
      )
    elif readable:
      parts.append(f"Är den befintliga kopplingen fel, koppla bort den händelsen först (reconcile_unmatch med händelsens id). {summarised}")
    return {"message": " ".join(parts), "code": "ENTRY_ALREADY_LINKED"}
  lead = f"Verifikatet saknar en matchande rad på {account}." if one else f"Verifikatets rader på {account} motsvarar inte summan av de valda händelserna."
  if not readable:
    return {"message": lead, "code": "INVALID_CANDIDATE"}
  sums = f"Verifikatet har {_kr(entry_net)} på {account} och {'händelsen' if one else 'händelserna'} är {_kr(rows_total)}."
  return {"message": f"{lead} {sums} {summarised}", "code": "INVALID_CANDIDATE"}


async def read_linked_amounts(session: AsyncSession, company_id: UUID | str, journal_entry_id: str) -> list[dict[str, Any]]:
  """The rows already on a verifikat, whatever their status or date, as {id, belopp_skatteverket}. Raises on a failed read."""
  linked, error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      """
      SELECT id, belopp_skatteverket FROM skattekonto_transactions
       WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid) ORDER BY id
      """,
      {"c": str(company_id), "je": journal_entry_id},
    ),
  )
  if linked is None:
    raise RuntimeError(LINKED_ROWS_READ_FAILED) from error
  return linked


async def fetch_rows_linked_to_entries(session: AsyncSession, company_id: UUID | str, journal_entry_ids: Sequence[str]) -> list[dict[str, Any]]:
  """Every row that holds one of the verifikat, as {id, journal_entry_id, amount}: one read for the dry run and the staged preview,
  so the two never differ on what a verifikat carries. Raises on a failed read."""
  linked, error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      """
      SELECT id, journal_entry_id, belopp_skatteverket AS amount FROM skattekonto_transactions
       WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[])) ORDER BY id
      """,
      {"c": str(company_id), "ids": list(journal_entry_ids)},
    ),
  )
  if linked is None:
    raise db_error(error, "Kunde inte läsa kopplade rader") from error
  return linked


async def read_entry_for_link(session: AsyncSession, company_id: UUID | str, journal_entry_id: str) -> dict[str, Any] | None:
  """The verifikat with its status and lines, None when it is not the company's or cannot be read."""

  async def read() -> dict[str, Any] | None:
    ids = {"c": str(company_id), "je": journal_entry_id}
    entry = await db.one(session, "SELECT id, status FROM journal_entries WHERE id = CAST(:je AS uuid) AND company_id = CAST(:c AS uuid)", ids)
    if entry is None:
      return None
    lines = await db.rows(
      session, "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid) ORDER BY id", ids
    )
    return {**entry, "lines": lines}

  return await db.guarded(session, read, None)


async def _read_rows(session: AsyncSession, company_id: UUID | str, ids: Sequence[str]) -> list[dict[str, Any]]:
  return await db.guarded(
    session,
    lambda: db.rows(
      session,
      """
      SELECT id, belopp_skatteverket, journal_entry_id, is_ignored, status FROM skattekonto_transactions
       WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id
      """,
      {"c": str(company_id), "ids": list(ids)},
    ),
    [],
  )


async def _claim(session: AsyncSession, company_id: UUID | str, ids: Sequence[str], journal_entry_id: str, race_message: str) -> None:
  """Point the rows at the verifikat, all or nothing: guarded on each still being open, so a concurrent link loses cleanly."""

  async def write() -> None:
    claimed = await db.rows(
      session,
      """
      UPDATE skattekonto_transactions SET journal_entry_id = CAST(:je AS uuid), suggested_journal_entry_id = NULL, suggested_at = NULL
       WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NULL AND NOT is_ignored
      RETURNING id
      """,
      {"c": str(company_id), "ids": list(ids), "je": journal_entry_id},
    )
    if len(claimed) != len(ids):
      # Rolls the savepoint back: a group is never left half linked.
      raise SkattekontoLinkError(race_message, "LINK_RACE")

  _, error = await db.attempt(session, write)
  if error is not None:
    raise SkattekontoLinkError(f"Kunde inte koppla: {pg_error_message(error)}", "LINK_RACE") from error


@dataclass(frozen=True, slots=True)
class _Link:
  via: SettleVia
  remainder: Decimal


async def _judge(
  session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]], journal_entry_id: str, allow_remainder: bool, account: str | None
) -> _Link:
  from api.skatteverket.service import resolve_skattekonto_account

  entry = await read_entry_for_link(session, company_id, journal_entry_id)
  if entry is None:
    raise SkattekontoLinkError("Verifikatet hittades inte.", "ENTRY_NOT_FOUND")
  if entry["status"] == "reversed":
    raise SkattekontoLinkError("Verifikatet är makulerat och kan inte kopplas.", "INVALID_CANDIDATE")
  account = account or await resolve_skattekonto_account(session, company_id)
  linked = await read_linked_amounts(session, company_id, journal_entry_id)
  held, amounts = [num(row["belopp_skatteverket"]) for row in linked], [num(row["belopp_skatteverket"]) for row in rows]
  evaluation = evaluate_skattekonto_link(entry["lines"], held, amounts, allow_remainder=allow_remainder, account=account)
  if not evaluation["ok"]:
    held_by = [row["id"] for row in linked]
    refusal = skattekonto_link_refusal(
      evaluation,
      entry_net=skattekonto_entry_net(entry["lines"], account)["net"],
      rows_total=round_ore(sum(amounts, Decimal(0))),
      row_count=len(rows),
      already_linked=len(linked),
      linked_total=round_ore(sum(held, Decimal(0))),
      linked_ids=held_by,
      account=account,
    )
    raise SkattekontoLinkError(refusal["message"], refusal["code"], held_by if refusal["code"] == "ENTRY_ALREADY_LINKED" else None)
  if evaluation["via"] == "partial" and entry["status"] != "posted":
    raise SkattekontoLinkError(_PARTIAL_NEEDS_POSTED, "INVALID_CANDIDATE")
  return _Link(evaluation["via"], evaluation["remainder"])


async def link_skattekonto_row(
  session: AsyncSession, company_id: UUID | str, transaction_id: str, journal_entry_id: str, *, allow_remainder: bool = False, account: str | None = None
) -> dict[str, Any]:
  """Link one open row to one verifikat: {skattekonto_transaction_id, journal_entry_id, via, remainder}. Raises SkattekontoLinkError on
  every refusal. `account`: the skattekonto account when the caller resolved it."""
  row = next(iter(await _read_rows(session, company_id, [transaction_id])), None)
  if row is None:
    raise SkattekontoLinkError("Skattekonto-transaktionen hittades inte.", "TRANSACTION_NOT_FOUND")
  if row["journal_entry_id"]:
    raise SkattekontoLinkError("Transaktionen är redan kopplad till ett verifikat.", "ALREADY_BOOKED")
  if row["is_ignored"]:
    raise SkattekontoLinkError("Transaktionen är ignorerad. Återställ den innan du kopplar.", "ROW_IGNORED")
  if row["status"] != "booked":
    raise SkattekontoLinkError("En kommande händelse kan inte kopplas ännu.", "INVALID_CANDIDATE")
  link = await _judge(session, company_id, [row], journal_entry_id, allow_remainder, account)
  await _claim(session, company_id, [transaction_id], journal_entry_id, "Transaktionen kopplades av någon annan samtidigt.")
  return {"skattekonto_transaction_id": transaction_id, "journal_entry_id": journal_entry_id, "via": link.via, "remainder": link.remainder}


async def link_skattekonto_rows(
  session: AsyncSession,
  company_id: UUID | str,
  transaction_ids: Sequence[str],
  journal_entry_id: str,
  *,
  allow_remainder: bool = False,
  account: str | None = None,
) -> dict[str, Any]:
  """Link 1 to 50 open rows to one verifikat, all or nothing: {skattekonto_transaction_ids, journal_entry_id, via, remainder}. Together
  with the rows already on it they must settle it, unless `allow_remainder`."""
  ids = list(dict.fromkeys(transaction_ids))
  if not 1 <= len(ids) <= _MAX_GROUP_ROWS:
    raise SkattekontoLinkError(f"Välj mellan 1 och {_MAX_GROUP_ROWS} händelser.", "INVALID_CANDIDATE")
  rows = await _read_rows(session, company_id, ids)
  if len(rows) != len(ids):
    raise SkattekontoLinkError("Någon av skattekonto-transaktionerna hittades inte.", "TRANSACTION_NOT_FOUND")
  if any(row["journal_entry_id"] for row in rows):
    raise SkattekontoLinkError("En av transaktionerna är redan kopplad till ett verifikat.", "ALREADY_BOOKED")
  if any(row["is_ignored"] for row in rows):
    raise SkattekontoLinkError("En av transaktionerna är ignorerad. Återställ den innan du kopplar.", "ROW_IGNORED")
  if any(row["status"] != "booked" for row in rows):
    raise SkattekontoLinkError("En kommande händelse kan inte kopplas ännu.", "INVALID_CANDIDATE")
  link = await _judge(session, company_id, rows, journal_entry_id, allow_remainder, account)
  await _claim(session, company_id, ids, journal_entry_id, "En av transaktionerna kopplades av någon annan samtidigt.")
  return {"journal_entry_id": journal_entry_id, "via": link.via, "skattekonto_transaction_ids": ids, "remainder": link.remainder}


async def unlink_skattekonto_row(session: AsyncSession, company_id: UUID | str, transaction_id: str) -> dict[str, Any]:
  """Clear one row's link: {skattekonto_transaction_id, previous_journal_entry_id}. The verifikat is untouched; proposals are computed
  again on the next sync."""
  row = next(iter(await _read_rows(session, company_id, [transaction_id])), None)
  if row is None:
    raise SkattekontoLinkError("Skattekonto-transaktionen hittades inte.", "TRANSACTION_NOT_FOUND")
  if not row["journal_entry_id"]:
    raise SkattekontoLinkError("Transaktionen är inte kopplad till något verifikat.", "NOT_LINKED")
  _, error = await db.attempt(
    session,
    lambda: db.execute(
      session,
      """
      UPDATE skattekonto_transactions SET journal_entry_id = NULL
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid)
      """,
      {"id": transaction_id, "c": str(company_id), "je": row["journal_entry_id"]},
    ),
  )
  if error is not None:
    raise SkattekontoLinkError(f"Kunde inte koppla bort: {pg_error_message(error)}", "LINK_RACE") from error
  return {"skattekonto_transaction_id": transaction_id, "previous_journal_entry_id": row["journal_entry_id"]}


async def set_skattekonto_row_ignored(session: AsyncSession, company_id: UUID | str, transaction_id: str, ignored: bool) -> dict[str, Any]:
  """Ignore or restore one row: {skattekonto_transaction_id, is_ignored}. An ignored row never carries a link (a CHECK holds the same),
  and ignoring drops a standing proposal."""
  row = next(iter(await _read_rows(session, company_id, [transaction_id])), None)
  if row is None:
    raise SkattekontoLinkError("Skattekonto-transaktionen hittades inte.", "TRANSACTION_NOT_FOUND")
  linked_refusal = "En kopplad händelse kan inte ignoreras. Koppla bort den först."
  if ignored and row["journal_entry_id"]:
    raise SkattekontoLinkError(linked_refusal, "ALREADY_BOOKED")
  if bool(row["is_ignored"]) != ignored:
    # Guarded, so a booking that landed since the read matches no row instead of tripping the CHECK.
    write = "is_ignored = true, suggested_journal_entry_id = NULL, suggested_at = NULL" if ignored else "is_ignored = false"
    guard = "AND journal_entry_id IS NULL" if ignored else ""
    updated, error = await db.attempt(
      session,
      lambda: db.rows(
        session,
        f"UPDATE skattekonto_transactions SET {write} WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) {guard} RETURNING id",
        {"id": transaction_id, "c": str(company_id)},
      ),
    )
    if error is not None:
      raise SkattekontoLinkError(f"Kunde inte uppdatera: {pg_error_message(error)}", "LINK_RACE") from error
    if not updated:
      raise SkattekontoLinkError(linked_refusal, "ALREADY_BOOKED")
  return {"skattekonto_transaction_id": transaction_id, "is_ignored": ignored}
