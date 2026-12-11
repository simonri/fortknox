"""Request bodies of the byrå task routes (port of src/lib/byra/tasks/schemas.ts). The limits mirror the CHECKs of
public.byra_task_rules, so a body that passes here is one the table takes.

Zod's `.transform()` of each schema is the `parsed()` method: what validateBody handed the route.
"""

from typing import Annotated, Any, Literal, TypedDict

from api.common.api_schemas._shared import Uuid
from api.common.js_error import UNDEFINED
from api.common.zod import OMIT, RefineCtx, ZInt, ZodModel, ZString, gte, lte, max_len, min_len, trim, zod_refine
from api.teams.tasks.schedule import TaskCadence, TaskSchedule, schedule_for

# Clients one create may name at once: a firm's whole client list in one go.
MAX_CLIENTS_PER_CREATE = 500

type Title = Annotated[ZString, trim(), min_len(1), max_len(200)]
type NoteText = Annotated[ZString, trim(), max_len(2000)]
type Weekday = Annotated[ZInt, gte(1), lte(7)]
type MonthDay = Annotated[ZInt, gte(1), lte(31)]


def _note_or_null(note: str | None) -> str | None:
  """An empty note is no note."""
  return note or None


def _check_schedule(body: ZodModel, ctx: RefineCtx, *, required: bool) -> None:
  """A weekly schedule names a weekday and no day of the month; a monthly one the other way round."""
  cadence = getattr(body, "cadence", None)
  weekday = getattr(body, "weekday", None)
  month_day = getattr(body, "month_day", None)
  if cadence is None:
    if required or weekday is not None or month_day is not None:
      ctx.add("cadence is required with a weekday or a day of the month", ["cadence"])
    return
  day, other = ("weekday", "month_day") if cadence == "weekly" else ("month_day", "weekday")
  if getattr(body, day) is None:
    ctx.add(f"{day} is required for a {cadence} task", [day])
  if getattr(body, other) is not None:
    ctx.add(f"{other} is not used by a {cadence} task", [other])


class TaskRuleCreateInput(TypedDict):
  company_ids: list[str]
  title: str
  note: str | None
  assignee_user_id: str
  cadence: TaskCadence
  weekday: int | None
  month_day: int | None


class TaskRuleCreateSchema(ZodModel):
  company_ids: Annotated[list[Uuid], min_len(1), max_len(MAX_CLIENTS_PER_CREATE)]
  title: Title
  note: NoteText | None = None
  assignee_user_id: Uuid
  cadence: Literal["weekly", "monthly"]
  weekday: Weekday | None = None
  month_day: MonthDay | None = None

  @zod_refine
  def _refine(self) -> "TaskRuleCreateSchema":
    ctx = RefineCtx()
    _check_schedule(self, ctx, required=True)
    ctx.done()
    return self

  def parsed(self) -> TaskRuleCreateInput:
    schedule = schedule_for(self.cadence, self.weekday, self.month_day)
    return {
      # The database answers ids in lower case: an id sent in capitals is the same client.
      "company_ids": list(dict.fromkeys(company_id.lower() for company_id in self.company_ids)),
      "title": self.title,
      "note": _note_or_null(self.note),
      "assignee_user_id": self.assignee_user_id.lower(),
      "cadence": schedule["cadence"],
      "weekday": schedule["weekday"],
      "month_day": schedule["month_day"],
    }


class TaskRuleUpdateInput(TypedDict):
  """UNDEFINED leaves a field as it is (Zod's undefined)."""

  title: Any
  note: Any
  assignee_user_id: Any
  schedule: TaskSchedule | Any


class TaskRuleUpdateSchema(ZodModel):
  title: Title = OMIT
  note: NoteText | None = None
  assignee_user_id: Uuid = OMIT
  cadence: Literal["weekly", "monthly"] = OMIT
  weekday: Weekday | None = None
  month_day: MonthDay | None = None

  @zod_refine
  def _refine(self) -> "TaskRuleUpdateSchema":
    ctx = RefineCtx()
    _check_schedule(self, ctx, required=False)
    if not self.model_fields_set:
      ctx.add("nothing to change", [])
    ctx.done()
    return self

  def parsed(self) -> TaskRuleUpdateInput:
    given = self.model_fields_set
    return {
      "title": self.title if "title" in given else UNDEFINED,
      # Absent leaves the note as it is; null or an empty string removes it.
      "note": _note_or_null(self.note) if "note" in given else UNDEFINED,
      "assignee_user_id": self.assignee_user_id.lower() if "assignee_user_id" in given else UNDEFINED,
      "schedule": schedule_for(self.cadence, self.weekday, self.month_day) if "cadence" in given else UNDEFINED,
    }
