"""Reads and writes `company_formations` for the signed-in user (port of src/lib/formation/store.ts). Every statement is
scoped to the user's own id, so payment, company and setup columns can only change through the functions here.

Personnummer: a valid number the founder typed is sealed into `personnummerSealed` (the salary module's AES-256-GCM key)
with only its last four digits kept readable; an invalid one is never stored. Answers leave the server through
`public_answers`, which strips the sealed values."""

from datetime import UTC, date, datetime
from typing import Any, Final, Literal, TypedDict, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.common.invariants.uuid import is_uuid
from api.common.zod import js_trim, safe_parse, zod_output
from api.corporate.formation import repository
from api.corporate.formation.answers import Answers, FormationAnswersSchema, Party, empty_answers
from api.corporate.formation.rules import blocking_issues
from api.models.corporate import CompanyFormation, CompanyFormationStatus
from api.salary.personnummer import decrypt_personnummer, encrypt_personnummer, expand_personnummer_to_12, validate_personnummer

# 'paid' and the stripe_* columns are unused: nothing sets them.
type FormationStatus = Literal["draft", "paid", "submitted", "set_up", "cancelled"]
FORMATION_STATUSES: Final[tuple[FormationStatus, ...]] = get_args(FormationStatus.__value__)

type FormationStateCode = Literal["FORMATION_NOT_FOUND", "FORMATION_LOCKED", "FORMATION_INCOMPLETE", "FORMATION_ALREADY_SET_UP"]


class FormationView(TypedDict):
  id: str
  status: str
  answers: Answers
  # Every answer the documents need is given and breaks no rule, so the package opens. The package is free: nothing
  # else gates it.
  ready: bool
  submittedAt: str | None
  deedDate: str | None
  companyId: str | None
  setUpAt: str | None


class FormationStateError(Exception):
  def __init__(self, code: FormationStateCode) -> None:
    super().__init__(code)
    self.code = code


def parse_stored_answers(raw: Any) -> Answers:
  """Parse stored answers; a row written by an older shape still loads with defaults."""
  parsed = safe_parse(FormationAnswersSchema, raw if raw is not None else {})
  return dict(zod_output(parsed.data)) if parsed.success else empty_answers()


def _without(party: Party, *keys: str) -> Party:
  return {k: v for k, v in party.items() if k not in keys}


def public_answers(answers: Answers) -> Answers:
  """The answers as the browser may see them: no sealed values, no plain numbers."""
  return {
    **answers,
    "parties": [{**_without(p, "personnummerSealed"), "personnummer": ""} if p["type"] == "person" else p for p in answers["parties"]],
  }


def _seal_person(p: Party, prior: Party | None, now: datetime) -> Party:
  rest = {**_without(p, "personnummerSealed", "personnummerLast4"), "personnummer": ""}
  typed = js_trim(p.get("personnummer") or "")
  if typed:
    full = expand_personnummer_to_12(typed, now)
    if full and validate_personnummer(full)["valid"]:
      return {**rest, "personnummerSealed": encrypt_personnummer(full), "personnummerLast4": full[-4:]}
    # Not a valid number: never stored. The browser keeps what was typed.
    return rest
  if prior is not None and prior["type"] == "person" and prior.get("personnummerSealed"):
    kept = {**rest, "personnummerSealed": prior["personnummerSealed"]}
    return {**kept, "personnummerLast4": prior["personnummerLast4"]} if "personnummerLast4" in prior else kept
  return rest


def seal_answers(incoming: Answers, previous: Answers | None, now: datetime | None = None) -> Answers:
  """Merge what the browser sent with what is stored: a typed valid number is sealed, an empty field keeps the sealed
  number of the same party, and a sealed value sent from the browser is ignored."""
  at = now or datetime.now(UTC)
  before = {p["id"]: p for p in (previous["parties"] if previous is not None else [])}
  return {**incoming, "parties": [_seal_person(p, before.get(p["id"]), at) if p["type"] == "person" else p for p in incoming["parties"]]}


def open_answers(answers: Answers) -> Answers:
  """Server-side only: the answers with every sealed number opened, for documents and setup."""
  return {
    **answers,
    "parties": [
      {**p, "personnummer": decrypt_personnummer(p["personnummerSealed"])} if p["type"] == "person" and p.get("personnummerSealed") else p
      for p in answers["parties"]
    ],
  }


def is_ready(formation: CompanyFormation) -> bool:
  """The stored answers break no rule (a sealed personnummer counts as given)."""
  return not blocking_issues(parse_stored_answers(formation.answers))


def to_view(formation: CompanyFormation) -> FormationView:
  return {
    "id": str(formation.id),
    "status": formation.status.value,
    "answers": public_answers(parse_stored_answers(formation.answers)),
    "ready": is_ready(formation),
    "submittedAt": pg_value(formation.submitted_at),
    "deedDate": pg_value(formation.deed_date),
    "companyId": pg_value(formation.company_id),
    "setUpAt": pg_value(formation.set_up_at),
  }


async def get_formation(session: AsyncSession, user_id: UUID, formation_id: str) -> CompanyFormation | None:
  """None too for an id that is no uuid: nothing has it (Accounted's read failed on the cast)."""
  return await repository.get(session, user_id, UUID(formation_id)) if is_uuid(formation_id) else None


async def current_formation(session: AsyncSession, user_id: UUID) -> CompanyFormation | None:
  return await repository.current(session, user_id)


async def create_formation(session: AsyncSession, user_id: UUID, answers: Answers) -> CompanyFormation:
  return await repository.add(session, CompanyFormation(user_id=user_id, answers=seal_answers(answers, None)))


async def save_answers(session: AsyncSession, user_id: UUID, formation_id: str, incoming: Answers) -> CompanyFormation:
  """Save answers while the company is not yet set up."""
  formation = await get_formation(session, user_id, formation_id)
  if formation is None:
    raise FormationStateError("FORMATION_NOT_FOUND")
  if formation.status in (CompanyFormationStatus.SET_UP, CompanyFormationStatus.CANCELLED):
    raise FormationStateError("FORMATION_LOCKED")
  formation.answers = seal_answers(incoming, parse_stored_answers(formation.answers))
  await session.flush()
  return formation


async def mark_submitted(session: AsyncSession, user_id: UUID, formation_id: str, deed_date: str) -> CompanyFormation:
  """The founder says every founder has signed and the application is sent in."""
  formation = await get_formation(session, user_id, formation_id)
  if formation is None:
    raise FormationStateError("FORMATION_NOT_FOUND")
  if formation.status == CompanyFormationStatus.SET_UP:
    raise FormationStateError("FORMATION_ALREADY_SET_UP")
  if not is_ready(formation):
    raise FormationStateError("FORMATION_INCOMPLETE")
  formation.status = CompanyFormationStatus.SUBMITTED
  formation.submitted_at = datetime.now(UTC)
  formation.deed_date = date.fromisoformat(deed_date)
  await session.flush()
  return formation
