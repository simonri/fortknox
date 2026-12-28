"""Changes of the aktiekapital: nyemission (ABL 13 kap.), fondemission (12 kap.) and minskning (20 kap.), from the decision to
Bolagsverket's registration (port of src/lib/bolaget/capital/capital-changes.ts).

  Nyemission: the allotted shares go into the aktiebok genast (13:18) as nyemission entries carrying the decision; the payment is
  booked on 2082 Ej registrerat aktiekapital (kvotvärde) and 2097 Fri överkursfond (överkurs); full payment comes before
  registration (13:28); on registration the capital moves to 2081 (13:29). The decision is filed within six months (13:27).
  Fondemission: filed genast; on registration the fund (12:1) moves to 2081 and new shares, if any, go into the aktiebok (12:10).
  Minskning: filed within four months (20:19); effective on registration (20:20), when 2081 moves to 2091 (loss cover, free fund)
  or to 2890 (repayment owed to the holders); the cancelled shares are struck from the aktiebok genast (20:21) and their holders
  told by post (20:18).

Each date the law sets becomes a deadline. Aktiebok entries other than a nyemission's allotment are made in Aktiebok, which holds
the share numbers; the warnings say when."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import DBAPIError

from api.bookkeeping import settlement_account
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message, pg_value
from api.common.dates import add_days_iso, add_months_iso, today_iso_stockholm
from api.common.zod import js_trim
from api.corporate import people, share_register
from api.corporate.capital import deadlines, postings, repository
from api.corporate.capital.types import CAPITAL_CHANGE_LABELS_SV, CapitalChangeKind, minskning_target_account
from api.corporate.capital.values import date_or_none, uuid_or_none, warning
from api.corporate.system_deadlines import SystemDeadlineDraft
from api.money import round_ore, to_double

_BANK_ACCOUNT = re.compile(r"19[0-9][0-9]")


async def load_capital_changes(ctx: OperationContext) -> list[dict[str, Any]]:
  return await repository.capital_changes(ctx.session, ctx.company_id)


async def _quota_value(ctx: OperationContext) -> float | None:
  """Kvotvärde from the company settings (aktiekapital / antal aktier), or None when either is missing."""
  capital, shares = await repository.share_capital_settings(ctx.session, ctx.company_id)
  return to_double(capital) / shares if capital and shares and capital > 0 and shares > 0 else None


def _refused(code: str, message_sv: str | None = None, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, message_sv=message_sv, details=details)


def _deadline_drafts(change_id: str, kind: CapitalChangeKind, decided_on: str) -> list[SystemDeadlineDraft]:
  key = f"bolaget:capital:{change_id}"
  if kind == "nyemission":
    return [
      SystemDeadlineDraft(
        source_key=f"{key}:registration",
        title="Anmäl nyemissionen till Bolagsverket",
        due_on=add_months_iso(decided_on, 6),
        priority="critical",
        notes=f"Nyemission beslutad {decided_on}. Beslutet ska anmälas för registrering inom sex månader, annars faller det "
        + "(13 kap. 27 och 30 §§ ABL). Aktierna ska vara fullt betalda innan registrering (13 kap. 28 §).",
      )
    ]
  if kind == "fondemission":
    return [
      SystemDeadlineDraft(
        source_key=f"{key}:registration",
        title="Anmäl fondemissionen till Bolagsverket",
        due_on=add_days_iso(decided_on, 7),
        priority="important",
        notes=f"Fondemission beslutad {decided_on}. Beslutet ska genast anmälas för registrering (12 kap. 10 § ABL).",
      )
    ]
  return [
    SystemDeadlineDraft(
      source_key=f"{key}:registration",
      title="Anmäl minskningen av aktiekapitalet till Bolagsverket",
      due_on=add_months_iso(decided_on, 4),
      priority="critical",
      notes=f"Minskning av aktiekapitalet beslutad {decided_on}. Beslutet ska anmälas för registrering inom fyra månader, annars "
      + "faller det (20 kap. 19 § ABL).",
    ),
    SystemDeadlineDraft(
      source_key=f"{key}:notice",
      title="Underrätta ägarna vars aktier dras in",
      due_on=add_days_iso(decided_on, 7),
      priority="important",
      notes=f"Minskning av aktiekapitalet beslutad {decided_on}. Ägare vars aktier dras in ska underrättas skriftligen per post (20 kap. 18 § ABL).",
    ),
  ]


def _check_nyemission(
  input_: Mapping[str, Any], capital: Decimal, allotments: Sequence[Mapping[str, Any]], warnings: list[dict[str, str]]
) -> OperationOutcome | Decimal:
  """The överkurs of the issue, or why it cannot be recorded."""
  share_count, price = input_["share_count"], input_.get("price_per_share")
  if share_count < 1:
    return _refused("VALIDATION_ERROR", "En nyemission ger ut minst en aktie.")
  if not (price and price > 0):
    return _refused("VALIDATION_ERROR", "Ange teckningskursen per aktie.")
  paid = round_ore(to_double(price) * share_count)
  if paid < capital:
    return _refused("VALIDATION_ERROR", "Teckningskursen kan inte vara lägre än kvotvärdet.")
  if allotments:
    allotted = sum(a["share_count"] for a in allotments)
    if allotted != share_count:
      return _refused("VALIDATION_ERROR", f"Tilldelningen ({allotted} aktier) stämmer inte med emissionen ({share_count} aktier).")
    for a in allotments:
      people.check_party_ref({"party_id": a.get("party_id"), "name": a.get("name"), "org_number": a.get("org_number")}, "tecknaren")
  else:
    warnings.append(
      warning(
        "CAPITAL_ALLOTMENT_MISSING",
        "Ange tilldelningen så förs de nya aktierna in i aktieboken genast (13 kap. 18 § ABL).",
        "Give the allotment so the new shares are entered in the share register at once (ABL 13:18).",
      )
    )
  if input_["decided_by"] == "styrelse":
    warnings.append(
      warning(
        "CAPITAL_BOARD_DECISION",
        "Ett styrelsebeslut om nyemission kräver bolagsstämmans bemyndigande eller godkännande; utan godkännande förs inget in i "
        + "aktieboken (13 kap. 32 § ABL).",
        "A board decision on a new issue needs the general meeting's authorisation or approval (ABL 13:32).",
      )
    )
  return round_ore(paid - capital)


async def create_capital_change(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """`input_`: {kind, decided_on, decided_by, decision_id, document_id, share_class_id, share_count (new or cancelled shares; 0 when
  only the kvotvärde changes), share_capital_amount (kvotvärde x share_count when absent), price_per_share, subscription_start,
  subscription_end, source_account (fondemission; 2091 when absent), purpose (minskning), allotments [{party_id, name, kind,
  org_number, share_count}], allotted_on (the decision day when absent), note}."""
  kind: CapitalChangeKind = input_["kind"]
  decided_on: str = input_["decided_on"]
  share_count = input_["share_count"]
  if decided_on > today_iso_stockholm():
    return _refused("BOLAGET_DATES_INVALID", "Beslutsdagen kan inte ligga i framtiden.")
  if not isinstance(share_count, int) or share_count < 0:
    return _refused("VALIDATION_ERROR", "Ange antalet aktier.")
  warnings: list[dict[str, str]] = []
  quota = await _quota_value(ctx)
  capital: Decimal | None = None
  if input_.get("share_capital_amount") is not None:
    capital = round_ore(input_["share_capital_amount"])
  elif quota is not None:
    capital = round_ore(quota * share_count)
  if not capital or capital <= 0:
    return _refused("VALIDATION_ERROR", "Ange hur mycket aktiekapitalet ändras (kvotvärdet saknas i företagsinställningarna).")

  premium = Decimal(0)
  purpose = input_.get("purpose")
  allotments: Sequence[Mapping[str, Any]] = input_.get("allotments") or []
  if kind == "nyemission":
    checked = _check_nyemission(input_, capital, allotments, warnings)
    if isinstance(checked, OperationOutcome):
      return checked
    premium = checked
  elif kind == "fondemission":
    warnings.append(
      warning(
        "CAPITAL_REGISTER_AFTER_REGISTRATION",
        "Nya aktier från fondemissionen förs in i aktieboken när Bolagsverket har registrerat beslutet (12 kap. 10 § ABL), under Aktiebok.",
        "New bonus shares are entered in the share register once Bolagsverket has registered the decision (ABL 12:10).",
      )
    )
  else:
    if not purpose:
      return _refused("VALIDATION_ERROR", "Ange ändamålet med minskningen.")
    warnings.append(
      warning(
        "CAPITAL_REGISTER_AFTER_REGISTRATION",
        "Aktier som dras in stryks ur aktieboken genast när minskningen registrerats (20 kap. 21 § ABL), under Aktiebok.",
        "Cancelled shares are struck from the share register as soon as the reduction is registered (ABL 20:21).",
      )
    )
  source = (input_.get("source_account") or "2091") if kind == "fondemission" else None
  target = minskning_target_account(purpose) if kind == "minskning" and purpose else None

  def price_total(count: int) -> Decimal:
    return round_ore(to_double(input_.get("price_per_share") or 0) * count)

  def share_event(a: Mapping[str, Any]) -> dict[str, Any]:
    return {
      "kind": "nyemission",
      "event_date": input_.get("allotted_on") or decided_on,
      "share_class_id": input_.get("share_class_id"),
      "to_party_id": a.get("party_id"),
      "to_name": a.get("name"),
      "to_kind": a.get("kind"),
      "to_org_number": a.get("org_number"),
      "share_count": a["share_count"],
      "price_total": price_total(a["share_count"]),
      "decision_id": input_.get("decision_id"),
    }

  # Every allotment must fit the aktiebok before anything is written.
  for a in allotments:
    check = await share_register.register_share_event(ctx, share_event(a), dry_run=True)
    if not check.ok:
      return check

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "kind": kind,
        "kind_label": CAPITAL_CHANGE_LABELS_SV[kind],
        "decided_on": decided_on,
        "decided_by": input_["decided_by"],
        "share_count": share_count,
        "share_capital_amount": capital,
        "premium_amount": premium,
        "source_account": source,
        "target_account": target,
        "allotments": [{"party_id": a.get("party_id"), "name": a.get("name"), "share_count": a["share_count"]} for a in allotments],
        "deadlines": [{"title": d.title, "due_on": d.due_on} for d in _deadline_drafts("preview", kind, decided_on)],
        "warnings": [w["message_sv"] for w in warnings],
      },
    )

  created: list[dict[str, Any]] = []
  created_via = "mcp" if getattr(ctx, "pending_operation_id", None) else "app"
  for a in allotments:
    outcome = await share_register.register_share_event(ctx, {**share_event(a), "created_via": created_via}, dry_run=False)
    if not outcome.ok:
      return replace(outcome, details={**(outcome.details or {}), "entered": [c["share_register_event_id"] for c in created]})
    if outcome.dry_run:
      return _refused("UNKNOWN_ERROR")
    created.append(
      {
        "party_id": outcome.data["to_party_id"],
        "share_count": a["share_count"],
        "amount": price_total(a["share_count"]),
        "share_register_event_id": outcome.data["share_register_event_id"],
      }
    )

  change_id = await repository.insert_capital_change(
    ctx.session,
    ctx.company_id,
    kind=kind,
    decided_on=date.fromisoformat(decided_on),
    decided_by=input_["decided_by"],
    decision_id=uuid_or_none(input_.get("decision_id")),
    document_id=uuid_or_none(input_.get("document_id")),
    share_class_id=uuid_or_none(input_.get("share_class_id")),
    share_count=share_count,
    share_capital_amount=capital,
    price_per_share=input_.get("price_per_share") if kind == "nyemission" else None,
    premium_amount=premium,
    subscription_start=date_or_none(input_.get("subscription_start")),
    subscription_end=date_or_none(input_.get("subscription_end")),
    source_account=source,
    purpose=purpose if kind == "minskning" else None,
    target_account=target,
    allotments=pg_value(created),
    status="decided",
    note=js_trim(input_.get("note") or "") or None,
    created_by=ctx.user_id,
  )
  for draft in _deadline_drafts(change_id, kind, decided_on):
    await deadlines.upsert_capital_deadline(ctx, draft)
  data = {
    "capital_change_id": change_id,
    "kind": kind,
    "share_capital_amount": capital,
    "premium_amount": premium,
    "share_register_event_ids": [c["share_register_event_id"] for c in created if c["share_register_event_id"]],
  }
  return OperationOutcome(ok=True, data=data, created=True, warnings=warnings)


async def book_capital_change(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """`input_`: {capital_change_id, step (payment: a nyemission's subscription money; registration: Bolagsverket registered the
  decision), date (the day the money came in, or the registration day), bank_account}."""
  change = await repository.capital_change(ctx.session, ctx.company_id, input_["capital_change_id"])
  if change is None:
    return _refused("CAPITAL_CHANGE_NOT_FOUND")
  if change["status"] != "decided":
    return _refused("CAPITAL_CHANGE_STATUS_INVALID", details={"status": change["status"]})
  step, on = input_["step"], input_["date"]
  if on > today_iso_stockholm():
    return _refused("BOLAGET_DATES_INVALID", "Datumet kan inte ligga i framtiden.")
  if on < change["decided_on"]:
    return _refused("BOLAGET_DATES_INVALID", "Datumet kan inte ligga före beslutet.")
  bank: str | None = input_.get("bank_account")
  if bank is None:
    bank = await settlement_account.resolve_primary_bank_account(ctx.session, ctx.company_id, ctx.log)
  if not _BANK_ACCOUNT.fullmatch(bank):
    return _refused("VALIDATION_ERROR", "Ange ett bankkonto (19xx).")

  kind: CapitalChangeKind = change["kind"]
  capital: Decimal = change["share_capital_amount"]
  if step == "payment":
    if kind != "nyemission":
      return _refused("CAPITAL_CHANGE_STATUS_INVALID", "Bara en nyemission betalas in.")
    if change["payment_entry_id"]:
      return _refused("CAPITAL_CHANGE_STATUS_INVALID", "Inbetalningen är redan bokförd.")
    lines = postings.nyemission_payment_lines(bank, capital, change["premium_amount"])
  elif kind == "nyemission":
    # Full payment comes before registration (ABL 13:28).
    if not change["payment_entry_id"]:
      return _refused("CAPITAL_CHANGE_NOT_PAID")
    lines = postings.nyemission_registration_lines(capital)
  elif kind == "fondemission":
    lines = postings.fondemission_lines(change["source_account"] or "2091", capital)
  else:
    lines = postings.minskning_lines(change["target_account"] or "2091", capital)

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "capital_change_id": change["id"],
        "kind": kind,
        "step": step,
        "entry_date": on,
        "lines": postings.preview_lines(lines),
        "warnings": [],
      },
    )

  label = CAPITAL_CHANGE_LABELS_SV[kind]
  description = f"{label}: inbetalning" if step == "payment" else f"{label}: registrerad {on}"
  entry_id = await postings.post_capital_entry(ctx, entry_date=on, description=description, lines=lines, category=None)
  marked: dict[str, Any] = (
    {"payment_entry_id": uuid_or_none(entry_id)}
    if step == "payment"
    else {"registration_entry_id": uuid_or_none(entry_id), "registered_on": date.fromisoformat(on), "status": "registered"}
  )
  try:
    async with ctx.session.begin_nested():
      await repository.update_capital_change(ctx.session, ctx.company_id, change["id"], **marked)
  except DBAPIError as e:
    ctx.log.error("[bolaget] capital change booked but not marked", companyId=str(ctx.company_id), capitalChangeId=change["id"], error=pg_error_message(e))  # noqa: TRY400 - the TS log.error, no traceback
    return OperationOutcome(ok=False, code="CAPITAL_CHANGE_UPDATE_FAILED", partial_posted_ids={"journal_entry_id": entry_id})
  if step == "registration":
    await deadlines.complete_capital_deadlines(ctx, f"bolaget:capital:{change['id']}:registration")
  status = "registered" if step == "registration" else "decided"
  return OperationOutcome(ok=True, data={"capital_change_id": change["id"], "step": step, "journal_entry_id": entry_id, "status": status})
