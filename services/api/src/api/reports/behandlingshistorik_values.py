"""How the behandlingshistorik reads the JSON its sources return and prints a value (the helpers of
src/lib/reports/behandlingshistorik.ts). Rows are PostgREST's JSON: timestamps are strings, numbers int or float."""

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NotRequired, TypedDict

from api.common.format import intl_decimal
from api.common.js_error import js_slice, js_str
from api.common.js_json import js_key_order, js_number, js_stringify, js_to_number
from api.common.pdf.number_text import js_date_parse_ms
from api.companies.attribution import format_actor_attribution
from api.reports.behandlingshistorik_labels import EMPLOYEE_VALUE_LABELS, SETTINGS_VALUE_LABELS
from api.reports.behandlingshistorik_types import BehandlingshistorikActorType, BehandlingshistorikCategory, BehandlingshistorikSource

type Row = Mapping[str, Any]
type State = Mapping[str, Any]
type UserLabels = Mapping[str, str]

MAX_VALUE_LENGTH = 80
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)


class RawActor(TypedDict):
  """An actor before its user label is resolved."""

  type: BehandlingshistorikActorType
  user_id: str | None
  actor_label: str | None


class RawVerifiedPrincipal(TypedDict):
  role: str
  user_id: str | None


class RawEvent(TypedDict):
  """A BehandlingshistorikEvent before user labels are resolved."""

  id: str
  occurred_at: str
  category: BehandlingshistorikCategory
  code: str
  event: str
  object: str | None
  actor: RawActor
  verified: NotRequired[RawVerifiedPrincipal]
  details: list[str]
  source: BehandlingshistorikSource
  count: int


# ── times ───────────────────────────────────────────────────────────────


def to_ms(value: Any) -> float:
  """Date.parse: epoch milliseconds, NaN for no timestamp."""
  if not isinstance(value, str) or not value:
    return math.nan
  try:
    at = datetime.fromisoformat(value)
    if at.tzinfo is not None:
      return (at - _EPOCH) // _MILLISECOND
  except ValueError:
    pass
  ms = js_date_parse_ms(value)
  return math.nan if ms is None else ms


def to_iso(value: str | None) -> str | None:
  """The instant as toISOString() writes it; a value that is no timestamp comes back as it is."""
  if not value:
    return None
  ms = to_ms(value)
  return value if math.isnan(ms) else (_EPOCH + ms * _MILLISECOND).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def instant(row: Row, column: str) -> str:
  """to_iso of a NOT NULL timestamp column."""
  return to_iso(row[column]) or ""


def is_within(value: str | None, from_ms: float, to_ms_bound: float) -> bool:
  return from_ms <= to_ms(value) <= to_ms_bound


# ── values ──────────────────────────────────────────────────────────────


def truncate(value: str) -> str:
  """At most MAX_VALUE_LENGTH UTF-16 units, the last an ellipsis when cut."""
  if len(value) * 2 <= MAX_VALUE_LENGTH or len(value.encode("utf-16-le", "surrogatepass")) <= MAX_VALUE_LENGTH * 2:
    return value
  return f"{js_slice(value, MAX_VALUE_LENGTH - 1)}…"


def fmt_value(value: Any, key: str | None = None) -> str:
  if value is None or value == "":
    return "(tomt)"
  if isinstance(value, bool):
    return "Ja" if value else "Nej"
  if isinstance(value, int | float):
    return js_number(value)
  if isinstance(value, str):
    labels = (SETTINGS_VALUE_LABELS.get(key) or EMPLOYEE_VALUE_LABELS.get(key) or {}) if key else {}
    return truncate(labels.get(value, value))
  if not value:
    return "(tomt)"
  if isinstance(value, dict):
    # Settings maps such as default_voucher_series_per_source_type read better as "import: A, manual: A" than as raw JSON.
    return truncate(", ".join(f"{k}: {_text(value[k])}" for k in js_key_order(value)))
  return truncate(", ".join(map(_text, value)))


def _text(value: Any) -> str:
  return value if isinstance(value, str) else js_stringify(value)


def same(a: Any, b: Any) -> bool:
  return a is b or js_stringify(a) == js_stringify(b)


def diff_fields(old_state: State | None, new_state: State | None, labels: Mapping[str, str]) -> tuple[list[str], list[str]]:
  """diffFields: one "Label: old → new" line per changed labelled key, in the labels' order, and those keys."""
  before, after = old_state or {}, new_state or {}
  keys = [key for key in labels if not same(before.get(key), after.get(key))]
  return [f"{labels[key]}: {fmt_value(before.get(key), key)} → {fmt_value(after.get(key), key)}" for key in keys], keys


def fmt_amount(value: float) -> str:
  return intl_decimal(value, minimum_fraction_digits=2, maximum_fraction_digits=2)


def fmt_kronor(value: float) -> str:
  """Whole kronor with Swedish grouping, for a limit."""
  return intl_decimal(value, maximum_fraction_digits=0)


def text_of(value: Any) -> str | None:
  """A non-empty string, else None."""
  return value if isinstance(value, str) and value else None


def num_of(value: Any) -> float | None:
  """A JSON number, else None."""
  return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def to_number(value: Any) -> float:
  """Number(value) of a JSON scalar; NaN for anything that is no number."""
  if value is None:
    return 0.0
  if isinstance(value, bool | int | float):
    return float(value)
  return js_to_number(value) if isinstance(value, str) else math.nan


def finite(state: State, key: str) -> float | None:
  """Number(state[key]) when the key is there and that is finite: null reads as 0, as in JS."""
  if key not in state:
    return None
  number = to_number(state[key])
  return number if math.isfinite(number) else None


def finite_set(state: State, key: str) -> float | None:
  """finite, for a value that has to be set."""
  return None if state.get(key) is None else finite(state, key)


def strings(value: Any) -> list[str]:
  return [js_str(item) for item in value] if isinstance(value, list) else []


def length(value: Any) -> int:
  return len(value) if isinstance(value, list) else 0


def joined(*parts: str | None) -> str | None:
  """The parts that are there with a space between, None when there is none."""
  return " ".join(part for part in parts if part) or None


def voucher_label(series: Any, number: Any) -> str | None:
  return None if number is None else f"{series if isinstance(series, str) else ''}{js_str(number)}"


def entry_voucher(entry: Row | None) -> str | None:
  return voucher_label(entry["voucher_series"], entry["voucher_number"]) if entry else None


def describe_lines(lines: Sequence[Any]) -> str:
  return "; ".join(map(_describe_line, lines))


def _describe_line(line: Any) -> str:
  if not isinstance(line, dict | list):
    return js_str(line)
  fields = line if isinstance(line, dict) else {}
  account, debit, credit = text_of(fields.get("account_number")) or "?", num_of(fields.get("debit_amount")) or 0, num_of(fields.get("credit_amount")) or 0
  return f"{account} {f'D {fmt_amount(debit)}' if debit > 0 else f'K {fmt_amount(credit)}'}"


# ── actors ──────────────────────────────────────────────────────────────


def normalise_actor_type(value: Any) -> BehandlingshistorikActorType:
  match value:
    case "api_key" | "mcp_oauth" | "cron" | "agent_chat" | "system" | "service_account":
      return value
    case _:
      return "user"


def user_actor(user_id: str | None) -> RawActor:
  return {"type": "user", "user_id": user_id, "actor_label": None}


def system_actor(label: str | None = None) -> RawActor:
  return {"type": "system", "user_id": None, "actor_label": label}


def format_actor_label(actor: RawActor, user_labels: UserLabels) -> str:
  """The label the report shows. An agent is named with the person it acted for ("Claude åt anna@example.se"), never by its
  credential's name."""
  person = user_labels.get(actor["user_id"]) if actor["user_id"] else None
  if person is None and actor["user_id"]:
    person = f"Användare {actor['user_id'][:8]}"
  label = actor["actor_label"]
  match actor["type"]:
    case "api_key" | "mcp_oauth" | "agent_chat" | "service_account":
      return format_actor_attribution(actor["type"], label, person)
    case "cron":
      return f"Schemalagd körning: {label}" if label else "Schemalagd körning"
    case "system":
      return f"Systemet: {label}" if label else "Systemet"
    case _:
      return person if person is not None else "Okänd användare"


def format_verified_label(verified: RawVerifiedPrincipal, user_labels: UserLabels) -> str:
  """What the committing request ran as: a signed-in user, the application server, or a direct database connection."""
  role, user_id = verified["role"], verified["user_id"]
  match role:
    case "authenticated" if not user_id:
      return "Inloggad användare (inget användar-id)"
    case "authenticated":
      return f"Inloggad användare: {user_labels.get(user_id or '', f'Användare {(user_id or "")[:8]}')}"
    case "service_role":
      return "Applikationsservern (service_role)"
    case "anon":
      return "Ej inloggad (anon)"
    case _:
      return f"Direkt databasanslutning ({role})"
