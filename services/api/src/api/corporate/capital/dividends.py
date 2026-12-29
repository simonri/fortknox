"""The dividend register (port of src/lib/bolaget/capital/dividends.ts): a vinstutdelning from the stämma's decision to the
payout, split per holder from the aktiebok and booked through the engine.

  create_dividend         records the decision (ABL 18 kap.) and splits it over the holders on the decisive day; checks it against
                          fritt eget kapital (17:3) and warns.
  book_dividend           books the decision (D 2098 or 2091 / K 2898) on the decision day and freezes the split; refuses a
                          dividend above the fritt eget kapital.
  pay_dividend            books the payout (D 2898 / K bank), or links the payout verifikat already booked from the bank.
  cancel_dividend         a decided dividend not yet booked.
  record_ledger_dividend  the one-time "who received" step for a dividend booked before the aktiebok existed: recipients and
                          amounts entered by hand against the 2898 payout already in the ledger, so KU31 can be filed for it.

The functions take plain inputs, so a stämma decision or an owner tax view can call them. Every write is dry-runnable; the dry
run answers what the approver sees."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, entry_lines, settlement_account
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message, pg_value
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.zod import js_trim
from api.corporate import people, share_register
from api.corporate.capital import deadlines, free_equity, postings, repository
from api.corporate.capital.dividend_math import DividendAmount, split_dividend
from api.corporate.capital.free_equity import FreeEquityCheck
from api.corporate.capital.postings import CapitalLine
from api.corporate.capital.types import DIVIDEND_LIABILITY_ACCOUNT, DividendSourceAccount, RecordDateBasis
from api.corporate.capital.values import kr, refused, uuid_or_none, warning
from api.corporate.system_deadlines import SystemDeadlineDraft
from api.corporate.types import HOLDING_KINDS, RegisterParty
from api.money import Number, round_ore, sum_ore
from api.reports import trial_balance

# {party_id, share_count, amount, by_class: [{share_class_id, code, shares}]}
type DistributionRecord = Mapping[str, Any]
type Warnings = list[dict[str, str]]


async def load_dividends(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  return await repository.dividends(session, company_id)


async def load_dividend(session: AsyncSession, company_id: UUID, dividend_id: str, *, lock: bool = False) -> dict[str, Any] | None:
  """`lock`: for a step about to be written, so that a second approval waits here and then reads the status the first one left."""
  return await repository.dividend(session, company_id, dividend_id, lock=lock)


async def load_distributions(session: AsyncSession, company_id: UUID, dividend_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
  """The split per dividend, the largest part first."""
  out: dict[str, list[dict[str, Any]]] = {}
  if not dividend_ids:
    return out
  for row in await repository.distributions(session, company_id, list(dividend_ids)):
    out.setdefault(row.pop("dividend_id"), []).append(row)
  for rows in out.values():
    rows.sort(key=lambda r: (-r["amount"], r["party_id"]))
  return out


# -- The split --


@dataclass(frozen=True, slots=True)
class _Split:
  rows: Sequence[DistributionRecord]
  total: Decimal
  total_shares: int
  amount_per_share: Number | None
  parties: Mapping[str, RegisterParty]
  as_of: str
  warnings: Warnings
  is_avstamningsbolag: bool


async def _split_from_register(
  ctx: OperationContext, *, record_date: str, decided_on: str, payment_date: str, share_class_ids: Sequence[str] | None, amount: DividendAmount
) -> _Split:
  today = today_iso_stockholm()
  as_of = min(record_date, today)
  data = await share_register.load_share_register_data(ctx, as_of)
  warnings: Warnings = []
  if record_date > today:
    warnings.append(
      warning(
        "DIVIDEND_RECORD_DATE_AHEAD",
        f"Avstämningen sker {record_date}; fördelningen bygger på aktieboken i dag. Byter aktier ägare före dess, kontrollera "
        + "fördelningen innan utdelningen bokförs.",
        f"The decisive day is {record_date}; the split uses today's register. If shares change hands before then, check the split before booking.",
      )
    )
  if any(e["kind"] in HOLDING_KINDS and decided_on < e["event_date"] <= payment_date for e in data["events"]):
    warnings.append(
      warning(
        "DIVIDEND_OWNERSHIP_CHANGED",
        "Aktier har bytt ägare mellan beslutsdagen och betalningsdagen. Kontrollera vilken dag som avgör vem som får utdelningen.",
        "Shares changed hands between the decision and the payment day. Check which day decides who receives the dividend.",
      )
    )
  split = split_dividend(data["summary"]["holders"], amount, share_class_ids)
  return _Split(
    rows=split["rows"],
    total=split["total"],
    total_shares=split["total_shares"],
    amount_per_share=split["amount_per_share"],
    parties=data["parties"],
    as_of=as_of,
    warnings=warnings,
    is_avstamningsbolag=data["is_avstamningsbolag"],
  )


def _equity_warnings(check: FreeEquityCheck, *, prudence_confirmed: bool, blocking: bool) -> Warnings:
  out: Warnings = []
  if check["basis"] == "unavailable":
    out.append(
      warning(
        "DIVIDEND_EQUITY_UNCHECKED",
        "Det fria egna kapitalet kunde inte kontrolleras: det finns inget tidigare räkenskapsår med bokföring här. Kontrollera "
        + "beloppsspärren mot den senast fastställda balansräkningen (17 kap. 3 § ABL).",
        "Free equity could not be checked: no earlier fiscal year with bookkeeping is in the books. Check the limit against the last "
        + "adopted balance sheet (ABL 17:3).",
      )
    )
  else:
    if not check["adopted_on"]:
      out.append(
        warning(
          "DIVIDEND_BALANCE_SHEET_NOT_ADOPTED",
          f"Inget datum för årsstämman är registrerat för räkenskapsåret som slutade {check['balance_date']}. Utdelning får bara ske "
          + "på grundval av en fastställd balansräkning (17 kap. 3 § ABL).",
          f"No årsstämma date is recorded for the fiscal year ending {check['balance_date']}. A dividend rests on an adopted balance sheet (ABL 17:3).",
        )
      )
    if check["exceeds"] and not blocking:
      amount, available = kr(check["amount"]), kr(check["available"])
      out.append(
        warning(
          "DIVIDEND_EXCEEDS_FREE_EQUITY",
          f"Utdelningen ({amount} kr) överstiger det fria egna kapitalet som finns kvar ({available} kr). Den kan inte bokföras (17 kap. 3 § ABL).",
          f"The dividend ({amount} kr) exceeds the free equity left ({available} kr). It cannot be booked (ABL 17:3).",
        )
      )
  if not prudence_confirmed:
    out.append(
      warning(
        "DIVIDEND_PRUDENCE_UNCONFIRMED",
        "Bekräfta att utdelningen är försvarlig med hänsyn till bolagets kapitalbehov, likviditet och ställning (försiktighetsregeln, "
        + "17 kap. 3 § andra stycket ABL).",
        "Confirm the dividend is justifiable given the company's capital needs, liquidity and position (prudence rule, ABL 17:3 second paragraph).",
      )
    )
  return out


def _identity_warnings(rows: Sequence[DistributionRecord], parties: Mapping[str, RegisterParty]) -> Warnings:
  found = [parties.get(r["party_id"]) for r in rows]
  missing = sum(1 for p in found if p and p["kind"] == "person" and not p["personnummer_masked"])
  if missing == 0:
    return []
  return [
    warning(
      "DIVIDEND_HOLDER_IDENTITY_MISSING",
      f"{'En mottagare' if missing == 1 else f'{missing} mottagare'} saknar personnummer. Lägg till det under Aktiebok innan "
      + "kontrolluppgiften KU31 skapas.",
      f"{missing} recipient(s) have no personnummer. Add it under Aktiebok before the KU31 file is made.",
    )
  ]


def _preview_holders(rows: Sequence[DistributionRecord], parties: Mapping[str, RegisterParty]) -> list[dict[str, Any]]:
  holders = []
  for r in rows:
    p = parties.get(r["party_id"])
    identity = (p["org_number"] if p["kind"] == "company" else p["personnummer_masked"]) if p else None
    holders.append(
      {
        "party_id": r["party_id"],
        "name": p["name"] if p else "",
        "kind": p["kind"] if p else "person",
        "identity": identity,
        "share_count": r["share_count"],
        "amount": r["amount"],
      }
    )
  return holders


def _equity_summary(check: FreeEquityCheck) -> dict[str, Any]:
  return {
    "basis": check["basis"],
    "balance_date": check["balance_date"],
    "adopted_on": check["adopted_on"],
    "free_equity": check["free_equity"],
    "later_transfers": check["later_transfers"],
    "available": check["available"],
    "exceeds": check["exceeds"],
  }


async def _replace_distributions(ctx: OperationContext, dividend_id: str, rows: Sequence[DistributionRecord]) -> None:
  await repository.delete_distributions(ctx.session, ctx.company_id, dividend_id)
  if rows:
    values = [{"party_id": UUID(r["party_id"]), "share_count": r["share_count"], "amount": r["amount"], "by_class": pg_value(r["by_class"])} for r in rows]
    await repository.insert_distributions(ctx.session, ctx.company_id, dividend_id, values)


async def _claim_and_post(
  ctx: OperationContext,
  dividend_id: str,
  *,
  while_status: str,
  claim: Mapping[str, Any],
  entry_date: str,
  description: str,
  lines: Sequence[CapitalLine],
) -> str | None:
  """Move the dividend a step, only while its status is still the one found, then post: two approvals racing each other cannot
  both post. None when another call got there first. A refusal of the engine (a locked period, a closed year) releases the claim
  with the savepoint and reaches the caller."""
  async with ctx.session.begin_nested():
    if not await repository.update_dividend(ctx.session, ctx.company_id, dividend_id, while_status=while_status, **claim):
      return None
    return await postings.post_capital_entry(ctx, entry_date=entry_date, description=description, lines=lines, category="owner.transfer")


async def _mark_entry(ctx: OperationContext, dividend_id: str, column: str, entry_id: str, log_message: str) -> OperationOutcome | None:
  """Write the posted verifikat on the dividend; the failure to answer when that is refused."""
  try:
    async with ctx.session.begin_nested():
      await repository.update_dividend(ctx.session, ctx.company_id, dividend_id, **{column: UUID(entry_id)})
  except DBAPIError as e:
    ctx.log.error(log_message, companyId=str(ctx.company_id), dividendId=dividend_id, error=pg_error_message(e))  # noqa: TRY400 - the TS log.error, no traceback
    return OperationOutcome(ok=False, code="DIVIDEND_UPDATE_FAILED", partial_posted_ids={column: entry_id})
  return None


def _year(day: str) -> int:
  return int(day[:4])


# -- Create --


@dataclass(frozen=True, slots=True)
class DividendDates:
  payment_date: str
  record_date: str
  basis: RecordDateBasis


def resolve_dividend_dates(input_: Mapping[str, Any]) -> DividendDates | str:
  """The betalningsdag and the decisive day of {decided_on, payment_date, record_date_basis, record_date}, or why they do not
  hold, in Swedish."""
  decided_on: str = input_["decided_on"]
  payment_date: str = input_.get("payment_date") or decided_on
  if payment_date < decided_on:
    return "Betalningsdagen kan inte ligga före beslutsdagen."
  basis: RecordDateBasis = input_.get("record_date_basis") or "decision_date"
  if basis == "decision_date":
    return DividendDates(payment_date, decided_on, basis)
  if basis == "payment_date":
    return DividendDates(payment_date, payment_date, basis)
  record_date: str | None = input_.get("record_date")
  if not record_date:
    return "Ange vilken dag som avgör vem som får utdelningen."
  return DividendDates(payment_date, record_date, basis)


def _created(dividend_id: str, status: str, total: Decimal, record_date: str, payment_date: str, rows: Sequence[DistributionRecord]) -> dict[str, Any]:
  return {
    "dividend_id": dividend_id,
    "status": status,
    "total_amount": total,
    "record_date": record_date,
    "payment_date": payment_date,
    "distributions": [{"party_id": r["party_id"], "share_count": r["share_count"], "amount": r["amount"]} for r in rows],
  }


async def create_dividend(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """`input_`: {decided_on, decided_by, decision_id, document_id, amount_per_share or total_amount (one of the two: the amount per
  share, ABL 18:3, or a total to split), share_class_ids (the classes the dividend is paid on; all when empty),
  record_date_basis, record_date (required when the basis is 'other'), payment_date (the betalningsdag, ABL 18:3; the decision
  day when absent), prudence_confirmed, note}."""
  decided_on: str = input_["decided_on"]
  if decided_on > today_iso_stockholm():
    return refused("BOLAGET_DATES_INVALID", "Beslutsdagen kan inte ligga i framtiden.")
  per_share, stated_total = input_.get("amount_per_share"), input_.get("total_amount")
  amount: DividendAmount
  if per_share is not None and stated_total is None:
    amount = {"kind": "per_share", "amount_per_share": per_share}
  elif stated_total is not None and per_share is None:
    amount = {"kind": "total", "total": stated_total}
  else:
    return refused("VALIDATION_ERROR", "Ange antingen belopp per aktie eller ett totalbelopp.")
  dates = resolve_dividend_dates(input_)
  if isinstance(dates, str):
    return refused("BOLAGET_DATES_INVALID", dates)
  share_class_ids = list(dict.fromkeys(input_.get("share_class_ids") or [])) or None

  split = await _split_from_register(
    ctx, record_date=dates.record_date, decided_on=decided_on, payment_date=dates.payment_date, share_class_ids=share_class_ids, amount=amount
  )
  if split.is_avstamningsbolag:
    return refused("SHARE_REGISTER_AVSTAMNINGSBOLAG")
  if not split.rows or split.total <= 0:
    return refused("DIVIDEND_NO_HOLDERS")

  prudence = input_.get("prudence_confirmed") is True
  check = await free_equity.check_free_equity(ctx.session, ctx.company_id, decided_on, split.total)
  warnings = [
    *split.warnings,
    *_equity_warnings(check, prudence_confirmed=prudence, blocking=False),
    *_identity_warnings(split.rows, split.parties),
  ]
  if input_["decided_by"] == "extra_stamma":
    warnings.append(
      warning(
        "DIVIDEND_EXTRA_STAMMA_REGISTRATION",
        "Ett beslut om utdelning på en extra bolagsstämma ska genast anmälas till Bolagsverket för registrering (18 kap. 10 § ABL).",
        "A dividend decided at an extra general meeting is filed with Bolagsverket for registration at once (ABL 18:10).",
      )
    )

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "decided_on": decided_on,
        "decided_by": input_["decided_by"],
        "record_date": dates.record_date,
        "record_date_basis": dates.basis,
        "payment_date": dates.payment_date,
        "register_as_of": split.as_of,
        "amount_per_share": split.amount_per_share,
        "total_amount": split.total,
        "total_shares": split.total_shares,
        "holders": _preview_holders(split.rows, split.parties),
        "equity": _equity_summary(check),
        "warnings": [w["message_sv"] for w in warnings],
      },
    )

  dividend_id = await repository.insert_dividend(
    ctx.session,
    ctx.company_id,
    decided_on=date.fromisoformat(decided_on),
    decided_by=input_["decided_by"],
    decision_id=uuid_or_none(input_.get("decision_id")),
    document_id=uuid_or_none(input_.get("document_id")),
    origin="register",
    share_class_ids=[UUID(id_) for id_ in share_class_ids] if share_class_ids else None,
    amount_per_share=split.amount_per_share,
    total_amount=split.total,
    record_date=date.fromisoformat(dates.record_date),
    record_date_basis=dates.basis,
    payment_date=date.fromisoformat(dates.payment_date),
    prudence_confirmed=prudence,
    equity_check=pg_value(_equity_summary(check)),
    status="decided",
    note=js_trim(input_.get("note") or "") or None,
    created_by=ctx.user_id,
  )
  await _replace_distributions(ctx, dividend_id, split.rows)

  if input_["decided_by"] == "extra_stamma":
    await deadlines.upsert_capital_deadline(
      ctx,
      SystemDeadlineDraft(
        source_key=f"bolaget:dividend:{dividend_id}:registration",
        title="Anmäl utdelningsbeslutet från extra bolagsstämma till Bolagsverket",
        due_on=decided_on,
        priority="important",
        notes=f"Utdelning beslutad på extra bolagsstämma {decided_on}. Beslutet ska genast anmälas för registrering (18 kap. 10 § ABL).",
      ),
    )
  data = _created(dividend_id, "decided", split.total, dates.record_date, dates.payment_date, split.rows)
  return OperationOutcome(ok=True, data=data, created=True, warnings=warnings)


# -- Book the decision --


async def choose_source_account(session: AsyncSession, company_id: UUID, decided_on: str, total: Number) -> DividendSourceAccount:
  """2098 while it holds the result the dividend is taken from (before the stämma moved it to 2091), else 2091."""
  period_id = await engine.find_fiscal_period(session, company_id, decided_on)
  if not period_id:
    return "2091"
  tb = await trial_balance.generate_trial_balance(session, company_id, period_id, closing_entry="include", to_date=decided_on)
  row = next((r for r in tb["rows"] if r["account_number"] == "2098"), None)
  credit = round_ore(row["closing_credit"] - row["closing_debit"]) if row else Decimal(0)
  return "2098" if credit >= round_ore(total) else "2091"


async def book_dividend(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """`input_`: {dividend_id, source_account, prudence_confirmed (confirms the prudence assessment, ABL 17:3 second paragraph, at
  booking)}."""
  dividend = await load_dividend(ctx.session, ctx.company_id, input_["dividend_id"], lock=not dry_run)
  if dividend is None:
    return refused("DIVIDEND_NOT_FOUND")
  if dividend["status"] != "decided":
    return refused("DIVIDEND_STATUS_INVALID", details={"status": dividend["status"]})
  dividend_id: str = dividend["id"]
  decided_on: str = dividend["decided_on"]

  rows: Sequence[DistributionRecord]
  parties: Mapping[str, RegisterParty]
  total: Decimal = dividend["total_amount"]
  warnings: Warnings = []
  if dividend["origin"] == "register":
    per_share = dividend["amount_per_share"]
    split = await _split_from_register(
      ctx,
      record_date=dividend["record_date"],
      decided_on=decided_on,
      payment_date=dividend["payment_date"],
      share_class_ids=dividend["share_class_ids"],
      amount={"kind": "total", "total": total} if per_share is None else {"kind": "per_share", "amount_per_share": per_share},
    )
    if not split.rows:
      return refused("DIVIDEND_NO_HOLDERS")
    rows, total, parties = split.rows, split.total, split.parties
    warnings += split.warnings
  else:
    rows = (await load_distributions(ctx.session, ctx.company_id, [dividend_id])).get(dividend_id, [])
    parties = await people.load_register_parties(ctx.session, ctx.company_id, [r["party_id"] for r in rows])

  check = await free_equity.check_free_equity(ctx.session, ctx.company_id, decided_on, total, exclude_dividend_id=dividend_id)
  if check["exceeds"]:
    return refused(
      "DIVIDEND_EXCEEDS_FREE_EQUITY",
      details={
        "amount": check["amount"],
        "available": check["available"],
        "free_equity": check["free_equity"],
        "later_transfers": check["later_transfers"],
        "balance_date": check["balance_date"],
      },
    )
  prudence = dividend["prudence_confirmed"] or input_.get("prudence_confirmed") is True
  warnings += [*_equity_warnings(check, prudence_confirmed=prudence, blocking=True), *_identity_warnings(rows, parties)]

  source: DividendSourceAccount = input_.get("source_account") or await choose_source_account(ctx.session, ctx.company_id, decided_on, total)
  lines = postings.dividend_decision_lines(source, total)

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "dividend_id": dividend_id,
        "entry_date": decided_on,
        "source_account": source,
        "total_amount": total,
        "lines": postings.preview_lines(lines),
        "holders": _preview_holders(rows, parties),
        "equity": _equity_summary(check),
        "warnings": [w["message_sv"] for w in warnings],
      },
    )

  # The split as booked: refreshed from the register while the dividend is still decided.
  if dividend["origin"] == "register":
    await _replace_distributions(ctx, dividend_id, rows)
  claim = {
    "status": "booked",
    "source_account": source,
    "total_amount": total,
    "prudence_confirmed": prudence,
    "equity_check": pg_value(_equity_summary(check)),
  }
  entry_id = await _claim_and_post(
    ctx, dividend_id, while_status="decided", claim=claim, entry_date=decided_on, description=f"Beslutad utdelning {decided_on}", lines=lines
  )
  if entry_id is None:
    return refused("DIVIDEND_STATUS_INVALID")
  if failure := await _mark_entry(ctx, dividend_id, "decision_entry_id", entry_id, "[bolaget] dividend booked but not marked"):
    return failure
  await deadlines.sync_ku31_deadline(ctx, _year(dividend["payment_date"]))
  data = {"dividend_id": dividend_id, "status": "booked", "decision_entry_id": entry_id, "source_account": source, "total_amount": total}
  return OperationOutcome(ok=True, data=data, warnings=warnings)


# -- Pay --


async def _payout_lines(session: AsyncSession, company_id: UUID, *, entry_id: str | None = None, year: int | None = None) -> list[dict[str, Any]]:
  """The 2898 lines of posted verifikat of this company, read entry first (api.bookkeeping.entry_lines): of one verifikat, or of
  a year."""

  def entries(q: entry_lines.EntryLinesQuery) -> entry_lines.EntryLinesQuery:
    base = q.eq("company_id", company_id).eq("status", "posted")
    return base.eq("id", entry_id) if entry_id is not None else base.gte("entry_date", f"{year}-01-01").lte("entry_date", f"{year}-12-31")

  return await entry_lines.fetch_entry_lines(
    session,
    entry_columns="id, voucher_series, voucher_number, entry_date, description",
    line_columns="journal_entry_id, account_number, debit_amount",
    filter_entries=entries,
    filter_lines=lambda q: q.eq("account_number", DIVIDEND_LIABILITY_ACCOUNT),
  )


async def _payout_entry_debit(session: AsyncSession, company_id: UUID, entry_id: str) -> Decimal | None:
  """The 2898 debit of a posted verifikat of this company, or None when it is not one."""
  lines = await _payout_lines(session, company_id, entry_id=entry_id)
  return sum_ore(line["debit_amount"] for line in lines) if lines else None


async def _link_payout(ctx: OperationContext, dividend: Mapping[str, Any], entry_id: str, paid_on: str, *, dry_run: bool) -> OperationOutcome:
  """Link the payout verifikat already booked from the bank; nothing new is booked."""
  debit = await _payout_entry_debit(ctx.session, ctx.company_id, entry_id)
  if debit is None or debit <= 0:
    return refused("DIVIDEND_PAYOUT_ENTRY_INVALID")
  warnings: Warnings = []
  if debit != round_ore(dividend["total_amount"]):
    warnings.append(
      warning(
        "DIVIDEND_PAYOUT_AMOUNT_DIFFERS",
        f"Verifikatet debiterar 2898 med {kr(debit)} kr, utdelningen är {kr(dividend['total_amount'])} kr. Kontrollera att hela " + "utdelningen är utbetald.",
        f"The verifikat debits 2898 by {kr(debit)} kr; the dividend is {kr(dividend['total_amount'])} kr. Check the whole dividend was paid.",
      )
    )
  if dry_run:
    preview = {
      "dividend_id": dividend["id"],
      "paid_on": paid_on,
      "link_entry_id": entry_id,
      "debit_2898": debit,
      "warnings": [w["message_sv"] for w in warnings],
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  linked = await repository.update_dividend(
    ctx.session, ctx.company_id, dividend["id"], while_status="booked", status="paid", paid_on=date.fromisoformat(paid_on), payout_entry_id=UUID(entry_id)
  )
  if not linked:
    return refused("DIVIDEND_STATUS_INVALID")
  await deadlines.sync_ku31_deadline(ctx, _year(dividend["payment_date"]))
  data = {"dividend_id": dividend["id"], "status": "paid", "payout_entry_id": entry_id, "paid_on": paid_on, "linked": True}
  return OperationOutcome(ok=True, data=data, warnings=warnings)


async def pay_dividend(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """`input_`: {dividend_id, paid_on (the day the money left; the betalningsdag when absent), bank_account (19xx, the account the
  payout is booked from), journal_entry_id (a payout verifikat already booked, D 2898 / K bank: linked, nothing new is
  booked)}."""
  dividend = await load_dividend(ctx.session, ctx.company_id, input_["dividend_id"], lock=not dry_run)
  if dividend is None:
    return refused("DIVIDEND_NOT_FOUND")
  if dividend["status"] != "booked":
    return refused("DIVIDEND_STATUS_INVALID", details={"status": dividend["status"]})
  paid_on: str = input_.get("paid_on") or dividend["payment_date"]
  if paid_on > today_iso_stockholm():
    return refused("BOLAGET_DATES_INVALID", "Utbetalningsdagen kan inte ligga i framtiden.")
  if paid_on < dividend["decided_on"]:
    return refused("BOLAGET_DATES_INVALID", "Utbetalningen kan inte ligga före beslutet.")
  if input_.get("journal_entry_id"):
    return await _link_payout(ctx, dividend, input_["journal_entry_id"], paid_on, dry_run=dry_run)

  bank: str | None = input_.get("bank_account")
  if bank is None:
    bank = await settlement_account.resolve_primary_bank_account(ctx.session, ctx.company_id, ctx.log)
  dividend_id: str = dividend["id"]
  lines = postings.dividend_payout_lines(bank, dividend["total_amount"])
  if dry_run:
    preview = {
      "dividend_id": dividend_id,
      "paid_on": paid_on,
      "total_amount": dividend["total_amount"],
      "lines": postings.preview_lines(lines),
      "warnings": [],
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  entry_id = await _claim_and_post(
    ctx,
    dividend_id,
    while_status="booked",
    claim={"status": "paid", "paid_on": date.fromisoformat(paid_on)},
    entry_date=paid_on,
    description=f"Utbetald utdelning (beslut {dividend['decided_on']})",
    lines=lines,
  )
  if entry_id is None:
    return refused("DIVIDEND_STATUS_INVALID")
  if failure := await _mark_entry(ctx, dividend_id, "payout_entry_id", entry_id, "[bolaget] dividend payout booked but not marked"):
    return failure
  await deadlines.sync_ku31_deadline(ctx, _year(dividend["payment_date"]))
  data = {"dividend_id": dividend_id, "status": "paid", "payout_entry_id": entry_id, "paid_on": paid_on, "linked": False}
  return OperationOutcome(ok=True, data=data)


# -- Cancel --


async def cancel_dividend(ctx: OperationContext, dividend_id: str) -> OperationOutcome:
  dividend = await load_dividend(ctx.session, ctx.company_id, dividend_id, lock=True)
  if dividend is None:
    return refused("DIVIDEND_NOT_FOUND")
  if dividend["status"] != "decided":
    return refused("DIVIDEND_STATUS_INVALID", details={"status": dividend["status"]})
  await repository.update_dividend(ctx.session, ctx.company_id, dividend["id"], status="cancelled")
  return OperationOutcome(ok=True, data={"dividend_id": dividend["id"], "status": "cancelled"})


# -- Who received (dividends booked before the aktiebok) --


async def list_ledger_dividend_payouts(session: AsyncSession, company_id: UUID, year: int) -> list[dict[str, Any]]:
  """The payouts of a year in the ledger: posted verifikat that debit 2898, not yet linked to a dividend in the register. The
  starting point of the "who received" step for a dividend paid before the aktiebok existed."""
  lines = await _payout_lines(session, company_id, year=year)
  taken = await repository.linked_payout_entries(session, company_id)
  by_entry: dict[str, dict[str, Any]] = {}
  for line in lines:
    entry_id, entry = line["journal_entry_id"], line["journal_entries"]
    if entry_id in taken:
      continue
    payout = by_entry.setdefault(
      entry_id,
      {
        "journal_entry_id": entry_id,
        "voucher": format_voucher(entry),
        "entry_date": entry["entry_date"],
        "description": entry["description"] or "",
        "amount": Decimal(0),
      },
    )
    payout["amount"] = sum_ore([payout["amount"], line["debit_amount"]])
  return sorted((p for p in by_entry.values() if p["amount"] > 0), key=lambda p: p["entry_date"])


async def record_ledger_dividend(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Record who received a dividend the ledger already holds: the recipients and their amounts are entered by hand (names here;
  personnummer in the app's person form). Nothing is booked: the decision and the payout are the verifikat already posted.

  `input_`: {decided_on, decided_by, paid_on (the KU31 inkomstår follows it), payout_entry_id (the payout verifikat in the
  ledger, D 2898), decision_entry_id, recipients [a PartyRef with amount and share_count], note}."""
  decided_on: str = input_["decided_on"]
  paid_on: str = input_["paid_on"]
  recipients: Sequence[Mapping[str, Any]] = input_["recipients"]
  if paid_on < decided_on:
    return refused("BOLAGET_DATES_INVALID", "Utbetalningen kan inte ligga före beslutet.")
  if paid_on > today_iso_stockholm():
    return refused("BOLAGET_DATES_INVALID", "Utbetalningsdagen kan inte ligga i framtiden.")
  if not recipients:
    return refused("DIVIDEND_NO_HOLDERS")
  debit = await _payout_entry_debit(ctx.session, ctx.company_id, input_["payout_entry_id"])
  if debit is None or debit <= 0:
    return refused("DIVIDEND_PAYOUT_ENTRY_INVALID")
  total = sum_ore(r["amount"] for r in recipients)
  if total != debit:
    return refused(
      "DIVIDEND_RECIPIENTS_MISMATCH",
      f"Mottagarnas belopp ({kr(total)} kr) stämmer inte med utbetalningen på 2898 ({kr(debit)} kr).",
      {"recipients_total": total, "payout": debit},
    )
  if any(not r["amount"] > 0 for r in recipients):
    return refused("VALIDATION_ERROR", "Varje mottagare ska ha ett belopp över noll.")

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "decided_on": decided_on,
        "paid_on": paid_on,
        "payout_entry_id": input_["payout_entry_id"],
        "total_amount": total,
        "recipients": [{"party_id": r.get("party_id"), "name": r.get("name"), "amount": round_ore(r["amount"])} for r in recipients],
        "warnings": [],
      },
    )

  party_ids = [
    await people.ensure_register_party(ctx, {"party_id": r.get("party_id"), "name": r.get("name"), "kind": r.get("kind"), "org_number": r.get("org_number")})
    for r in recipients
  ]
  if len(set(party_ids)) != len(party_ids):
    return refused("VALIDATION_ERROR", "Samma mottagare finns med två gånger.")

  dividend_id = await repository.insert_dividend(
    ctx.session,
    ctx.company_id,
    decided_on=date.fromisoformat(decided_on),
    decided_by=input_["decided_by"],
    origin="ledger",
    total_amount=total,
    record_date=date.fromisoformat(decided_on),
    record_date_basis="decision_date",
    payment_date=date.fromisoformat(paid_on),
    status="decided",
    decision_entry_id=uuid_or_none(input_.get("decision_entry_id")),
    note=js_trim(input_.get("note") or "") or None,
    created_by=ctx.user_id,
  )
  rows = [
    {"party_id": party_id, "share_count": r.get("share_count") or 0, "amount": round_ore(r["amount"]), "by_class": []}
    for party_id, r in zip(party_ids, recipients, strict=True)
  ]
  await _replace_distributions(ctx, dividend_id, rows)
  await repository.update_dividend(
    ctx.session, ctx.company_id, dividend_id, status="paid", paid_on=date.fromisoformat(paid_on), payout_entry_id=UUID(input_["payout_entry_id"])
  )
  await deadlines.sync_ku31_deadline(ctx, _year(paid_on))
  return OperationOutcome(ok=True, data=_created(dividend_id, "paid", total, decided_on, paid_on, rows), created=True)
