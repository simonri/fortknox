"""The aktiebok (port of src/lib/bolaget/share-register.ts; ABL 5 kap.): read it as of a date, and add an entry.

Every entry is dated and kept (ABL 5:3, 5:9); a mistake is voided by a rattelse entry and entered again. The register has two phases.
While it is set up an entry carries the day of the event, so a company can enter its history, or the holdings it carries over from the
register it kept before (kind ingaende). Once every share is entered the setup is completed, and from then on an entry carries the day it
is made: a shareholder has rights against the company from the day they are entered (ABL 4:37, 7:2), so an entry never changes who the
register showed on an earlier day. The database holds the same rule (share_register_events_number) and refuses an entry the history
cannot hold (share_register_replay); this service checks the same rules first (share_entry.py) so the preview says why in Swedish, and
adds what only a person can judge as warnings: a förbehåll to clear, a holder without a personnummer, an emission not yet registered.

Who may add an entry is decided here, not at a door: the board keeps the aktiebok (ABL 5:7), so only the company's owner or an
administrator does, through the page, the API, an agent's approval or the capital events."""

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.service import require_company_admin
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_code
from api.common.dates import today_iso_stockholm
from api.common.zod import js_trim
from api.corporate import people, repository, share_entry
from api.corporate.capital.repository import share_capital_settings
from api.corporate.capital.values import date_or_none, refused, uuid_or_none, warning
from api.corporate.errors import answered_operation, bolaget_failure, bolaget_operation
from api.corporate.people import PartyRef
from api.corporate.register_state import HoldingsSummary, NoteProblem, ReplayResult, summarize_holdings
from api.corporate.share_capital_reconciliation import ShareCapitalReconciliation, reconcile_with_settings
from api.corporate.share_entry import MatchedParty, RegisterSettings, last_event_number, refuse_a_stale_register, stored_register
from api.corporate.types import RegisterParty, ShareClass, ShareEvent

# Said to a member who is neither the owner nor an administrator.
REGISTER_ADMIN_MESSAGE_SV: Final = "Bara företagets ägare eller en administratör kan föra in något i aktieboken (styrelsen ansvarar för den, 5 kap. 7 § ABL)."
_IN_USE_SV: Final = "Aktieboken är redan upplagd och i bruk."
_UNIQUE_VIOLATION: Final = "23505"


async def load_share_classes(session: AsyncSession, company_id: UUID) -> list[ShareClass]:
  return await repository.share_classes(session, company_id)


async def load_share_events(session: AsyncSession, company_id: UUID) -> list[ShareEvent]:
  """Every entry of the company's aktiebok, in entry order."""
  return await repository.share_events(session, company_id)


async def load_register_settings(session: AsyncSession, company_id: UUID) -> RegisterSettings:
  row = await repository.register_settings(session, company_id) or {}
  return {"is_avstamningsbolag": bool(row.get("is_avstamningsbolag")), "setup_completed_at": row.get("setup_completed_at")}


class ShareRegisterData(TypedDict):
  as_of: str
  is_avstamningsbolag: bool
  # When the setup was completed; None while the register is set up and an entry carries the day of the event.
  setup_completed_at: str | None
  classes: list[ShareClass]
  # Every entry, in entry order (the history), voided ones included.
  events: list[ShareEvent]
  replay: ReplayResult
  summary: HoldingsSummary
  # Every party the register names (holders, transferors, pledgees).
  parties: dict[str, RegisterParty]
  reconciliation: ShareCapitalReconciliation
  # Stored note entries the history cannot hold: left out of `replay`, to be voided with a rättelse.
  note_problems: list[NoteProblem]


async def _reconciled(session: AsyncSession, company_id: UUID, total_shares: int) -> ShareCapitalReconciliation:
  aktiekapital, antal_aktier = await share_capital_settings(session, company_id)
  return reconcile_with_settings(total_shares, aktiekapital=aktiekapital, antal_aktier=antal_aktier)


async def load_share_register_data(ctx: OperationContext, as_of: str | None = None) -> ShareRegisterData:
  """The aktiebok as of a date (today when None)."""
  today = today_iso_stockholm()
  day = as_of or today
  settings = await load_register_settings(ctx.session, ctx.company_id)
  classes = await load_share_classes(ctx.session, ctx.company_id)
  events = await load_share_events(ctx.session, ctx.company_id)
  replay = stored_register(events, day)
  named = [party_id for e in events for party_id in (e["from_party_id"], e["to_party_id"], e["counterparty_party_id"]) if party_id]
  # The settings hold today's figures: they are reconciled with the register as it stands today.
  current = stored_register(events) if day < today else replay
  return {
    "as_of": day,
    "is_avstamningsbolag": settings["is_avstamningsbolag"],
    "setup_completed_at": settings["setup_completed_at"],
    "classes": classes,
    "events": events,
    "replay": replay,
    "summary": summarize_holdings(replay["ranges"], classes),
    "parties": await people.load_register_parties(ctx.session, ctx.company_id, named),
    "reconciliation": await _reconciled(ctx.session, ctx.company_id, current["total_shares"]),
    "note_problems": current["note_problems"],
  }


async def load_share_capital_reconciliation(session: AsyncSession, company_id: UUID) -> ShareCapitalReconciliation:
  """The aktiebok as it stands today against the company settings, the same check the share register shows, for a reader that needs no
  more of the register (the årsredovisning's aktiekapital note prints the settings)."""
  events = await load_share_events(session, company_id)
  return await _reconciled(session, company_id, stored_register(events)["total_shares"])


async def _refuse_a_member(ctx: OperationContext) -> OperationOutcome | None:
  forbidden: OperationOutcome | None = await require_company_admin(ctx.session, ctx.user_id, ctx.company_id, REGISTER_ADMIN_MESSAGE_SV)
  return forbidden


async def _registered(ctx: OperationContext, ref: PartyRef | None, *, is_new: Any) -> tuple[PartyRef | None, dict[str, str] | None]:
  """A person given by name who is already in the registers is that person, unless the caller says it is somebody new."""
  if ref is None or ref.get("party_id") or ref.get("kind") != "person" or is_new:
    return ref, None
  match = await people.find_register_person_by_name(ctx.session, ctx.company_id, ref.get("name") or "")
  return ({"party_id": match["party_id"]}, match) if match else (ref, None)


async def _entry_parties(ctx: OperationContext, input_: Mapping[str, Any]) -> tuple[PartyRef | None, PartyRef | None, list[MatchedParty]]:
  """The receiver and the counterparty, each looked up among the register people, so the preview says who the entry is made for before
  anything is saved. Somebody new with the same name is entered with to_is_new (or counterparty_is_new)."""
  to, counterparty = share_entry.entry_parties(input_)
  if to:
    people.check_party_ref(to, "mottagaren")
  if counterparty:
    people.check_party_ref(counterparty, "motparten")
  matched: list[MatchedParty] = []
  to, match = await _registered(ctx, to, is_new=input_.get("to_is_new"))
  if match:
    matched.append({"field": "to", "party_id": match["party_id"], "name": match["name"]})
  counterparty, match = await _registered(ctx, counterparty, is_new=input_.get("counterparty_is_new"))
  if match:
    matched.append({"field": "counterparty", "party_id": match["party_id"], "name": match["name"]})
  from_id, to_id = input_.get("from_party_id"), to.get("party_id") if to else None
  await people.assert_parties_in_company(ctx.session, ctx.company_id, [from_id, to_id, counterparty.get("party_id") if counterparty else None])
  if input_["kind"] == "overlatelse" and to_id and to_id == from_id:
    share_entry.refuse("BOLAGET_PARTY_INVALID", "Överlåtaren och mottagaren är samma. Välj en annan mottagare.")
  return to, counterparty, matched


@bolaget_operation
async def register_share_event(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Add an aktiebok entry. The dry run answers the holdings before and after for the holders it touches, so the approver sees the change,
  and the warnings a person must judge.

  `input_` is a ShareEventIn, and also {share_class_id, to_share_class_id, decision_id, document_id, created_via}. `event_date` is the day
  of the event: while the register is set up the entry carries it; once it is in use the entry carries today, and an earlier day is kept
  as occurred_on. `expected_last_event_number` is the number of the last entry the caller saw (the preview's last_event_number): the entry
  is refused with SHARE_REGISTER_STALE when the register has moved on since, as a transfer previewed before a split would otherwise land
  on other shares."""
  today = today_iso_stockholm()
  given = share_entry.given_day(input_, today)
  # Checked here so every door answers the same, a preview included: a member is told before filling in a form or staging a proposal.
  if forbidden := await _refuse_a_member(ctx):
    return forbidden
  settings = await load_register_settings(ctx.session, ctx.company_id)
  classes = await load_share_classes(ctx.session, ctx.company_id)
  events = await load_share_events(ctx.session, ctx.company_id)
  if settings["is_avstamningsbolag"]:
    return refused("SHARE_REGISTER_AVSTAMNINGSBOLAG")
  last_number = last_event_number(events)
  refuse_a_stale_register(input_.get("expected_last_event_number"), last_number)

  in_use = settings["setup_completed_at"] is not None
  completes_setup = bool(input_.get("completes_setup"))
  warnings: list[dict[str, str]] = []
  days = share_entry.entry_days(input_, given, today, in_use=in_use, warnings=warnings)
  entry_class = share_entry.entry_class(input_, classes)
  to, counterparty, matched = await _entry_parties(ctx, input_)
  numbers = share_entry.entry_range(input_, events, days[0], entry_class["class_id"])
  share_entry.check_what_the_kind_needs(input_)
  candidate = share_entry.candidate_entry(input_, days=days, entry_class=entry_class, parties=(to, counterparty), numbers=numbers)
  replays = share_entry.replay_with(events, candidate)
  # A register is complete when it holds the company's shares: with this entry in, it must hold some.
  if completes_setup and stored_register([*events, candidate])["total_shares"] == 0:
    return refused("SHARE_REGISTER_EMPTY")
  warnings += share_entry.entry_warnings(input_, entry_class["share_class"], to, matched, completes_setup=completes_setup)
  if dry_run:
    preview = share_entry.entry_preview(
      input_, candidate, events, replays, entry_class=entry_class, parties=(to, counterparty), matched=matched, in_use=in_use, warnings=warnings
    )
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  if share_entry.is_completion_only(input_):
    return await _enter_the_completion(ctx, last_number, warnings)

  # The parties and the class first, then the entry.
  class_id = candidate["share_class_id"]
  if entry_class["creates_default"]:
    class_id = (await _insert_share_class(ctx, {"code": "A", "votes_per_share": 1}))["id"]
  to_party_id = await _party_id(ctx, to)
  counterparty_id = await _party_id(ctx, counterparty)
  row = await repository.insert_share_event(
    ctx.session,
    ctx.company_id,
    event_date=date_or_none(candidate["event_date"]),
    occurred_on=date_or_none(days[1]),
    kind=candidate["kind"],
    share_class_id=uuid_or_none(class_id) if candidate["kind"] in share_entry.CLASS_KINDS else None,
    to_share_class_id=uuid_or_none(candidate["to_share_class_id"]),
    from_party_id=uuid_or_none(candidate["from_party_id"]),
    to_party_id=uuid_or_none(to_party_id),
    range_start=candidate["range_start"],
    range_end=candidate["range_end"],
    transfer_reason=candidate["transfer_reason"],
    price_total=candidate["price_total"],
    ratio=candidate["ratio"],
    aktiebrev_number=candidate["aktiebrev_number"],
    aktiebrev_action=candidate["aktiebrev_action"],
    counterparty_party_id=uuid_or_none(counterparty_id),
    note_status=candidate["note_status"],
    corrects_event_id=uuid_or_none(candidate["corrects_event_id"]),
    registered_on=date_or_none(candidate["registered_on"]),
    decision_id=uuid_or_none(candidate["decision_id"]),
    document_id=uuid_or_none(candidate["document_id"]),
    note=candidate["note"],
    details={"forbehall_cleared": True} if input_.get("forbehall_cleared") else {},
    # The last entry this check saw: the database refuses the row when another entry got in between.
    based_on_event_number=last_number,
    created_by=ctx.user_id,
    created_via=input_.get("created_via") or ("mcp" if getattr(ctx, "pending_operation_id", None) else "app"),
  )
  data = {
    "share_register_event_id": row["id"],
    "event_number": row["event_number"],
    "kind": candidate["kind"],
    # The database has the last word on the day (share_register_events_number).
    "event_date": row["event_date"],
    "occurred_on": row["occurred_on"],
    "range_start": candidate["range_start"],
    "range_end": candidate["range_end"],
    "share_class_id": class_id if candidate["kind"] in share_entry.CLASS_KINDS else None,
    "from_party_id": candidate["from_party_id"],
    "to_party_id": to_party_id,
  }
  if completes_setup:
    # The entry is in and stays. Completing the setup is its own write: if it fails the register is still being set up, and the caller is
    # told.
    completed = await complete_share_register_setup(ctx, {}, dry_run=False)
    data["setup_completed_at"] = completed.data["setup_completed_at"] if completed.ok else None
    if not completed.ok:
      warnings.append(
        warning(
          "SHARE_REGISTER_SETUP_NOT_COMPLETED",
          "Anteckningen är införd, men aktieboken kunde inte markeras som upplagd. Markera den som upplagd under Aktiebok.",
          "The entry is made, but the share register could not be marked as set up. Mark it as set up in Aktiebok.",
        )
      )
  return OperationOutcome(ok=True, data=data, created=True, warnings=warnings)


async def _party_id(ctx: OperationContext, ref: PartyRef | None) -> str | None:
  """The party of a reference already looked for by name: a person still unnamed there is new."""
  if ref is None:
    return None
  if ref.get("party_id") or ref.get("kind") != "person":
    return await people.ensure_register_party(ctx, ref)
  return await people.create_register_party(ctx, ref)


async def _enter_the_completion(ctx: OperationContext, last_number: int, warnings: list[dict[str, str]]) -> OperationOutcome:
  """Nothing of its own to enter: completing the setup has the database write the register's note, and that note is what the caller gets
  back."""
  completed = await complete_share_register_setup(ctx, {"expected_last_event_number": last_number}, dry_run=False)
  if not completed.ok:
    return completed
  if not completed.data["completed_now"]:
    return refused("SHARE_REGISTER_SETUP_COMPLETE", _IN_USE_SV)
  completed_at = completed.data["setup_completed_at"]
  # The note is written in the completing write itself and carries its moment.
  events = await load_share_events(ctx.session, ctx.company_id)
  written = next((e for e in events if e["kind"] == "anteckning" and e["event_number"] > last_number and e["created_at"] == completed_at), None)
  if written is None:
    raise RuntimeError("share_register_events: the note of the completed setup was not written")
  nothing = dict.fromkeys(("occurred_on", "range_start", "range_end", "share_class_id", "from_party_id", "to_party_id"))
  data = {
    "share_register_event_id": written["id"],
    "event_number": written["event_number"],
    "kind": "anteckning",
    "event_date": written["event_date"],
    **nothing,
    "setup_completed_at": completed_at,
  }
  return OperationOutcome(ok=True, data=data, created=True, warnings=warnings)


@bolaget_operation
async def complete_share_register_setup(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Say that every share of the company is entered. From then on an entry carries the day it is made, and no opening holding is taken.
  The database enters the completion in the register as a dated note: it is the day ABL 5:3 counts the ten years of an earlier register
  from. Done once; a second call answers the first one's moment.

  `input_`: {expected_last_event_number}."""
  if forbidden := await _refuse_a_member(ctx):
    return forbidden
  settings = await load_register_settings(ctx.session, ctx.company_id)
  if settings["is_avstamningsbolag"]:
    return refused("SHARE_REGISTER_AVSTAMNINGSBOLAG")
  classes = await load_share_classes(ctx.session, ctx.company_id)
  events = await load_share_events(ctx.session, ctx.company_id)
  last_number = last_event_number(events)
  summary = summarize_holdings(stored_register(events)["ranges"], classes)
  held = {"total_shares": summary["total_shares"], "holders": len(summary["holders"])}
  if settings["setup_completed_at"] and not dry_run:
    return OperationOutcome(ok=True, data={"setup_completed_at": settings["setup_completed_at"], **held, "completed_now": False})
  refuse_a_stale_register(input_.get("expected_last_event_number"), last_number)
  if summary["total_shares"] == 0:
    return refused("SHARE_REGISTER_EMPTY")
  if dry_run:
    warnings: list[str] = []
    reconciliation = await _reconciled(ctx.session, ctx.company_id, summary["total_shares"])
    if reconciliation["status"] == "mismatch":
      warnings.append(
        f"Aktieboken har {summary['total_shares']} aktier men företagsuppgifterna anger {reconciliation['settings_shares']}. "
        + "Kontrollera vilket som stämmer innan aktieboken tas i bruk."
      )
    preview = {
      "already_completed_at": settings["setup_completed_at"],
      **held,
      "last_event_number": last_number,
      "consequence_sv": "Aktieboken tas i bruk. Härefter dateras varje anteckning den dag den förs in, och ingående innehav kan inte längre "
      + "föras in. Det antecknas i aktieboken och kan inte ångras. En aktiebok som fördes tidigare ska bevaras i minst tio år "
      + "(5 kap. 3 § ABL).",
      "warnings": warnings,
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  completed_at = await repository.save_register_settings(ctx.session, ctx.company_id, setup_completed_at=datetime.now(UTC), setup_completed_by=ctx.user_id)
  if not completed_at:
    raise RuntimeError("share_register_settings: the setup was not completed")
  return OperationOutcome(ok=True, data={"setup_completed_at": completed_at, **held, "completed_now": True})


_FORBEHALL: Final = ("forbehall_samtycke", "forbehall_forkop", "forbehall_hembud", "forbehall_omvandling", "forbehall_inlosen")
_CLASS_TEXTS: Final = ("name", "forbehall_text", "bolagsordning_reference")


def _text(value: str | None) -> str | None:
  return js_trim(value or "") or None


async def _insert_share_class(ctx: OperationContext, input_: Mapping[str, Any]) -> ShareClass:
  return await repository.insert_share_class(
    ctx.session,
    ctx.company_id,
    code=js_trim(input_["code"]),
    votes_per_share=input_["votes_per_share"],
    **{key: _text(input_.get(key)) for key in _CLASS_TEXTS},
    **{key: bool(input_.get(key)) for key in _FORBEHALL},
  )


def votes_ratio_warning(votes_per_share: Iterable[Any]) -> dict[str, str] | None:
  """ABL 4:5: no class may carry more than ten times the votes of another. A warning, not a refusal."""
  votes = [v for v in (Decimal(str(votes)) for votes in votes_per_share) if v > 0]
  if len(votes) < 2 or max(votes) <= min(votes) * 10:
    return None
  return warning(
    "SHARE_CLASS_VOTES_RATIO",
    "Ett aktieslag får ha högst tio gånger så många röster som ett annat (4 kap. 5 § ABL). Kontrollera bolagsordningen.",
    "One share class may carry at most ten times the votes of another (ABL 4:5). Check the articles of association.",
  )


async def _refuse_a_signed_in_member(ctx: OperationContext) -> OperationOutcome | None:
  """The write policies of share_classes and share_register_settings (user_is_company_admin), which no trigger holds: a signed-in member's
  write is refused. One without a session user (an API key, an approved proposal) passes, as the service role did."""
  if await repository.signed_in_member_is_no_admin(ctx.session, ctx.company_id):
    return refused("FORBIDDEN", REGISTER_ADMIN_MESSAGE_SV, {"required_roles": ["owner", "admin"]})
  return None


def _class_failure(error: Exception) -> OperationOutcome:
  if isinstance(error, DBAPIError) and pg_error_code(error) == _UNIQUE_VIOLATION:
    return refused("SHARE_CLASS_DUPLICATE")
  return bolaget_failure(error)


async def _create_share_class(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Add a share class. `input_`: {code, name, votes_per_share, forbehall_*, forbehall_text, bolagsordning_reference}."""
  classes, code = await load_share_classes(ctx.session, ctx.company_id), js_trim(input_["code"])
  if any(c["code"].lower() == code.lower() for c in classes):
    return refused("SHARE_CLASS_DUPLICATE")
  ratio = votes_ratio_warning([*(c["votes_per_share"] for c in classes), input_["votes_per_share"]])
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={**input_, "code": code, "warnings": [ratio["message_sv"]] if ratio else []})
  if forbidden := await _refuse_a_signed_in_member(ctx):
    return forbidden
  return OperationOutcome(ok=True, data=await _insert_share_class(ctx, input_), created=True, warnings=[ratio] if ratio else [])


create_share_class = answered_operation(_class_failure, _create_share_class)


@bolaget_operation
async def update_share_class(ctx: OperationContext, share_class_id: str, patch: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Change a share class's name, votes or förbehåll; only the keys sent. Its code stays: entries point at it."""
  classes = await load_share_classes(ctx.session, ctx.company_id)
  current = next((c for c in classes if c["id"] == share_class_id), None)
  if current is None:
    return refused("SHARE_CLASS_NOT_FOUND")
  fields = ("name", "votes_per_share", *_FORBEHALL, "forbehall_text", "bolagsordning_reference")
  changes = {key: _text(patch[key]) if key in _CLASS_TEXTS else patch[key] for key in fields if key in patch}
  votes = changes.get("votes_per_share", current["votes_per_share"])
  ratio = votes_ratio_warning(votes if c is current else c["votes_per_share"] for c in classes)
  if dry_run:
    warnings = [ratio["message_sv"]] if ratio else []
    preview = {"share_class_id": share_class_id, "code": current["code"], "changes": changes, "warnings": warnings}
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  if not changes:
    return OperationOutcome(ok=True, data=current)
  if forbidden := await _refuse_a_signed_in_member(ctx):
    return forbidden
  changed = await repository.update_share_class(ctx.session, ctx.company_id, share_class_id, changes)
  return OperationOutcome(ok=True, data=changed, warnings=[ratio] if ratio else [])


async def set_avstamningsbolag(ctx: OperationContext, value: bool) -> None:
  """Mark the company an avstämningsbolag, or not: the register then takes no entries (ABL 5:11-12)."""
  if await _refuse_a_signed_in_member(ctx):
    raise PermissionError(REGISTER_ADMIN_MESSAGE_SV)
  await repository.save_register_settings(ctx.session, ctx.company_id, is_avstamningsbolag=value)
