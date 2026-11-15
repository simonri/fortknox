"""Zod semantics on pydantic, for the request schemas ported from lib/api/schemas.ts (PLAN 4.9: Zod schemas become
pydantic).

What the TS clients and tests rely on, and pydantic does differently out of the box:

- Issues are `{code, path, message}` with Zod 4's codes (`invalid_type`, `too_small`, `too_big`, `invalid_format`,
  `invalid_value`, `not_multiple_of`, `unrecognized_keys`, `custom`). `issues_of` maps a pydantic ValidationError
  onto them; a validator that raises `zod_issue(code, message)` keeps its own code and message.
- `z.number()` refuses strings and `z.string()` refuses numbers: `ZodModel` is strict. `ZInt` takes an
  integer-valued float as JSON.parse does (1.0 is 1 in JS).
- A constraint's own message (`z.string().min(1, 'Beskrivning krävs')`) comes with the helpers below instead of
  `Field(min_length=...)`, whose message is pydantic's.
- Regexes are JS sources run through `js_regex` in Python `re` with re.ASCII: JS without the u flag has ASCII
  `\\d`/`\\w`/`\\b` but a Unicode `\\s`, and its `$` is the end of input. pydantic-core's Rust regex
  (`Field(pattern=...)`) is Unicode-aware and has no lookaround, so it is not used for ported patterns.
- `zod_output` is what `.parse()` returns: absent optional keys are absent, defaults are present.
"""

import math
import re
import types
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, PydanticUserError, Strict, TypeAdapter, ValidationError, model_validator
from pydantic.fields import FieldInfo
from pydantic_core import InitErrorDetails, PydanticCustomError

type ZodCode = Literal[
  "invalid_type", "too_small", "too_big", "invalid_format", "invalid_value", "not_multiple_of", "unrecognized_keys", "invalid_union", "custom"
]
type Path = list[str | int]

_ZOD_CODES = {"invalid_type", "too_small", "too_big", "invalid_format", "invalid_value", "not_multiple_of", "unrecognized_keys", "invalid_union", "custom"}


@dataclass(frozen=True, slots=True)
class ZodIssue:
  code: str
  path: Path
  message: str


class ZodValidationError(Exception):
  def __init__(self, issues: list[ZodIssue]) -> None:
    super().__init__("; ".join(i.message for i in issues))
    self.issues = issues


@dataclass(frozen=True, slots=True)
class SafeParseResult[T]:
  success: bool
  data: T | None = None
  error: ZodValidationError | None = None


def zod_issue(code: str, message: str, *, path: Sequence[str | int] = ()) -> PydanticCustomError:
  """A validation failure carrying Zod's code and message (ctx.addIssue). `path` is relative to where it is raised
  (a model validator uses it for `path: ['field']`)."""
  return PydanticCustomError(code, message, {"zod_path": list(path)})


class ZodModel(BaseModel):
  """z.object(): unknown keys stripped, no coercion. A field whose transform returned `UNDEFINED` (Zod's
  `.transform(v => v || undefined)`) reads as None and is absent from the parse output, as the key is in Zod's."""

  model_config = ConfigDict(strict=True, extra="ignore")

  @model_validator(mode="after")
  def _drop_undefined(self) -> Any:
    for name in list(self.model_fields_set):
      if getattr(self, name, None) is UNDEFINED:
        object.__setattr__(self, name, None)
        self.model_fields_set.discard(name)
    return self


class _Undefined:
  """JS `undefined` returned by a field transform; ZodModel turns it into an absent key."""

  _instance: "_Undefined | None" = None

  def __new__(cls) -> "_Undefined":
    if cls._instance is None:
      cls._instance = super().__new__(cls)
    return cls._instance

  def __repr__(self) -> str:
    return "UNDEFINED"

  def __bool__(self) -> bool:
    return False


UNDEFINED: Any = _Undefined()


def transform(fn: Callable[[Any], Any]) -> AfterValidator:
  """.transform(fn) on a field; `fn` may return UNDEFINED to drop the key."""
  return AfterValidator(fn)


class RefineCtx:
  """ctx.addIssue() of a .superRefine()/.refine() on an object: collect every issue, then `done()` raises them
  together (Zod reports all of them, in order)."""

  def __init__(self) -> None:
    self.issues: list[tuple[str, str, tuple[str | int, ...]]] = []

  def add(self, message: str, path: Sequence[str | int] = (), code: str = "custom") -> None:
    self.issues.append((code, message, tuple(path)))

  def done(self) -> None:
    if not self.issues:
      return
    raise ValidationError.from_exception_data(
      "refine",
      [InitErrorDetails(type=PydanticCustomError(code, message, {"zod_path": []}), loc=path, input=None) for code, message, path in self.issues],
    )


# `.optional()` on a field that is not `.nullable()`: `name: ZString = OMIT`. Absent stays absent (the default is
# never validated), while an explicit null is refused by the field's type. `.nullable().optional()` is
# `name: ZString | None = None`.
OMIT: Any = None


@dataclass(frozen=True, slots=True)
class TypeMessage:
  """z.string({ message }) / z.enum([...], { message }): the message of the schema's own type and option issues."""

  message: str


# ── Scalars ──────────────────────────────────────────────────────────────────────────────────────────────────


def _integral(value: Any) -> Any:
  if isinstance(value, float) and math.isfinite(value) and value.is_integer():
    return int(value)
  return value


def _finite(value: float) -> float:
  # JSON has no NaN/Infinity, but json.loads accepts them; z.number() refuses both.
  if not math.isfinite(value):
    raise zod_issue("invalid_type", "Invalid input: expected number, received number")
  return value


def _coerce_number(value: Any) -> Any:
  """z.coerce.number(): Number(value) before the number checks."""
  from api.common.js_json import js_to_number

  if isinstance(value, bool):
    return 1.0 if value else 0.0
  if value is None:
    return 0.0
  if isinstance(value, str):
    return js_to_number(value)
  if isinstance(value, int):
    return float(value)
  return value


# Zod 4.4.3 (Accounted's lockfile) reports ±Infinity as "received number"; later Zod releases say "received
# Infinity". The pinned version is the oracle.
def _not_nan(value: float) -> float:
  if math.isnan(value):
    raise zod_issue("invalid_type", "Invalid input: expected number, received NaN")
  if math.isinf(value):
    raise zod_issue("invalid_type", "Invalid input: expected number, received number")
  return value


def _js_int(value: float) -> int:
  if not value.is_integer():
    raise zod_issue("invalid_type", "Invalid input: expected int, received number")
  return int(value)


type ZString = Annotated[str, Strict()]
# z.coerce.number() and z.coerce.number().int() (query strings).
type ZCoerceNumber = Annotated[float, BeforeValidator(_coerce_number), Strict(), AfterValidator(_not_nan)]
type ZCoerceInt = Annotated[float, BeforeValidator(_coerce_number), Strict(), AfterValidator(_not_nan), AfterValidator(_js_int)]
type ZNumber = Annotated[float, Strict(), AfterValidator(_finite)]
type ZInt = Annotated[int, BeforeValidator(_integral), Strict()]
type ZBool = Annotated[bool, Strict()]


# ── Constraints (each raises Zod's code, with the schema's own message or Zod's default) ─────────────────────


def _kind(value: Any) -> str:
  if isinstance(value, str):
    return "string"
  if isinstance(value, list | tuple):
    return "array"
  if isinstance(value, set):
    return "set"
  return "number"


def _too_small(minimum: float, inclusive: bool, value: Any) -> str:
  kind = _kind(value)
  op = ">=" if inclusive else ">"
  if kind == "string":
    return f"Too small: expected string to have {op}{_n(minimum)} characters"
  if kind in ("array", "set"):
    return f"Too small: expected {kind} to have {op}{_n(minimum)} items"
  return f"Too small: expected number to be {op}{_n(minimum)}"


def _too_big(maximum: float, inclusive: bool, value: Any) -> str:
  kind = _kind(value)
  op = "<=" if inclusive else "<"
  if kind == "string":
    return f"Too big: expected string to have {op}{_n(maximum)} characters"
  if kind in ("array", "set"):
    return f"Too big: expected {kind} to have {op}{_n(maximum)} items"
  return f"Too big: expected number to be {op}{_n(maximum)}"


def _n(value: float) -> str:
  from api.common.js_json import js_number

  return js_number(value)


def _utf16_len(value: Any) -> int:
  if isinstance(value, str):
    return len(value.encode("utf-16-le", "surrogatepass")) // 2
  return len(value)


def min_len(n: int, message: str | None = None) -> AfterValidator:
  """.min(n) on a string (UTF-16 length, as JS) or an array."""

  def check(value: Any) -> Any:
    if _utf16_len(value) < n:
      raise zod_issue("too_small", message or _too_small(n, True, value))
    return value

  return AfterValidator(check)


def max_len(n: int, message: str | None = None) -> AfterValidator:
  def check(value: Any) -> Any:
    if _utf16_len(value) > n:
      raise zod_issue("too_big", message or _too_big(n, True, value))
    return value

  return AfterValidator(check)


def length(n: int, message: str | None = None) -> AfterValidator:
  def check(value: Any) -> Any:
    size = _utf16_len(value)
    if size > n:
      raise zod_issue("too_big", message or _too_big(n, True, value))
    if size < n:
      raise zod_issue("too_small", message or _too_small(n, True, value))
    return value

  return AfterValidator(check)


def gte(n: float, message: str | None = None) -> AfterValidator:
  """.min(n) / .gte(n) / .nonnegative() on a number."""

  def check(value: Any) -> Any:
    if value < n:
      raise zod_issue("too_small", message or _too_small(n, True, value))
    return value

  return AfterValidator(check)


def gt(n: float, message: str | None = None) -> AfterValidator:
  """.gt(n) / .positive()."""

  def check(value: Any) -> Any:
    if value <= n:
      raise zod_issue("too_small", message or _too_small(n, False, value))
    return value

  return AfterValidator(check)


def lte(n: float, message: str | None = None) -> AfterValidator:
  def check(value: Any) -> Any:
    if value > n:
      raise zod_issue("too_big", message or _too_big(n, True, value))
    return value

  return AfterValidator(check)


def lt(n: float, message: str | None = None) -> AfterValidator:
  def check(value: Any) -> Any:
    if value >= n:
      raise zod_issue("too_big", message or _too_big(n, False, value))
    return value

  return AfterValidator(check)


def int_check(message: str | None = None) -> AfterValidator:
  """.int() on a z.number() (ZInt already is one; this is for a ZNumber that needs its own message)."""

  def check(value: Any) -> Any:
    if isinstance(value, float) and not value.is_integer():
      raise zod_issue("invalid_type", message or "Invalid input: expected int, received number")
    return int(value) if isinstance(value, float) else value

  return AfterValidator(check)


def multiple_of(n: float, message: str | None = None) -> AfterValidator:
  def check(value: Any) -> Any:
    # Zod's floatSafeRemainder: compare on the larger number of decimals.
    def decimals(x: float) -> int:
      text = repr(float(x))
      if "e-" in text:
        return int(text.split("e-")[1])
      return len(text.split(".")[1]) if "." in text and not text.endswith(".0") else 0

    scale = max(decimals(value), decimals(n))
    if round(value * 10**scale) % round(n * 10**scale) != 0:
      raise zod_issue("not_multiple_of", message or f"Invalid number: must be a multiple of {_n(n)}")
    return value

  return AfterValidator(check)


# JS's \s (with or without the u flag): Unicode White_Space plus BOM, not Python's ASCII-only class.
_JS_SPACE_CLASS = "\\t\\n\\v\\f\\r \\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff"
# JS's `.` (no s flag): anything but a line terminator.
_JS_DOT = "[^\\n\\r\\u2028\\u2029]"


def js_regex(pattern: str) -> str:
  """A JS regex source (no u, m or s flag) as a Python pattern for re.ASCII: `$` is the end of input only (Python's
  also matches before a trailing newline), `\\s`/`\\S` and `.` take JS's characters, `(?<name>` is `(?P<name>`.
  `\\d`, `\\w` and `\\b` are ASCII in both under re.ASCII."""
  out: list[str] = []
  in_class = False
  i = 0
  while i < len(pattern):
    ch = pattern[i]
    if ch == "\\" and i + 1 < len(pattern):
      nxt = pattern[i + 1]
      if nxt == "s":
        out.append(_JS_SPACE_CLASS if in_class else f"[{_JS_SPACE_CLASS}]")
      elif nxt == "S":
        if in_class:
          raise ValueError(f"\\S inside a character class is not supported: /{pattern}/")
        out.append(f"[^{_JS_SPACE_CLASS}]")
      else:
        out.append(ch + nxt)
      i += 2
      continue
    if in_class:
      if ch == "]":
        in_class = False
      out.append(ch)
    elif ch == "[":
      in_class = True
      out.append(ch)
      # A leading ] or ^] is literal in Python but closes an empty class in JS; neither occurs in the ported schemas.
    elif ch == "$":
      out.append("\\Z")
    elif ch == ".":
      out.append(_JS_DOT)
    elif pattern.startswith("(?<", i) and not pattern.startswith(("(?<=", "(?<!"), i):
      out.append("(?P<")
      i += 3
      continue
    else:
      out.append(ch)
    i += 1
  return "".join(out)


def compile_js_regex(pattern: str, *, ignore_case: bool = False) -> re.Pattern[str]:
  return re.compile(js_regex(pattern), re.ASCII | (re.IGNORECASE if ignore_case else 0))


def regex(pattern: str, message: str | None = None, *, ignore_case: bool = False) -> AfterValidator:
  """.regex(/.../): the JS regex source, matched with JS semantics (compile_js_regex)."""
  compiled = compile_js_regex(pattern, ignore_case=ignore_case)

  def check(value: str) -> str:
    if not compiled.search(value):
      raise zod_issue("invalid_format", message or f"Invalid string: must match pattern /{pattern}/")
    return value

  return AfterValidator(check)


def refine[T](predicate: Callable[[T], bool], message: str = "Invalid input", *, code: str = "custom") -> AfterValidator:
  """.refine(fn, message) on a field."""

  def check(value: T) -> T:
    if not predicate(value):
      raise zod_issue(code, message)
    return value

  return AfterValidator(check)


# Zod 4's formats.
_UUID_RE = compile_js_regex(
  r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$"
)
_GUID_RE = compile_js_regex(r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
_EMAIL_RE = compile_js_regex(r"^(?!\.)(?!.*\.\.)([A-Za-z0-9_'+\-\.]*)[A-Za-z0-9_+-]@([A-Za-z0-9][A-Za-z0-9\-]*\.)+[A-Za-z]{2,}$")


def uuid(message: str | None = None) -> AfterValidator:
  """z.string().uuid() / z.uuid(): RFC 9562 variant and version, plus the nil and max UUIDs."""

  def check(value: str) -> str:
    if not _UUID_RE.match(value):
      raise zod_issue("invalid_format", message or "Invalid UUID")
    return value

  return AfterValidator(check)


def guid(message: str | None = None) -> AfterValidator:
  def check(value: str) -> str:
    if not _GUID_RE.match(value):
      raise zod_issue("invalid_format", message or "Invalid GUID")
    return value

  return AfterValidator(check)


def email(message: str | None = None) -> AfterValidator:
  """z.string().email(): Zod 4's default (Gmail-like) email pattern."""

  def check(value: str) -> str:
    if not _EMAIL_RE.match(value):
      raise zod_issue("invalid_format", message or "Invalid email address")
    return value

  return AfterValidator(check)


def url(message: str | None = None) -> AfterValidator:
  """z.string().url(): WHATWG URL parse with a scheme and a host."""
  from urllib.parse import urlsplit

  def check(value: str) -> str:
    try:
      parts = urlsplit(value.strip())
      ok = bool(parts.scheme) and bool(re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*$", parts.scheme)) and bool(parts.netloc or parts.path)
    except ValueError:
      ok = False
    if not ok:
      raise zod_issue("invalid_format", message or "Invalid URL")
    return value

  return AfterValidator(check)


def trim() -> BeforeValidator:
  """.trim(): runs before the string's checks. A non-string is left for the type check."""
  return BeforeValidator(lambda v: v.strip(_JS_WS) if isinstance(v, str) else v)


_JS_WS = " \t\n\v\f\r                 　﻿"


# ── Issues ───────────────────────────────────────────────────────────────────────────────────────────────────

_TYPE_NAMES = {
  "string_type": "string",
  "float_type": "number",
  "int_type": "int",
  "bool_type": "boolean",
  "list_type": "array",
  "tuple_type": "array",
  "set_type": "set",
  "dict_type": "object",
  "model_type": "object",
  "model_attributes_type": "object",
  "dataclass_type": "object",
  "none_required": "null",
}


def _received(value: Any) -> str:
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "boolean"
  if isinstance(value, int | float):
    return "number" if not (isinstance(value, float) and math.isnan(value)) else "NaN"
  if isinstance(value, str):
    return "string"
  if isinstance(value, list | tuple):
    return "array"
  if isinstance(value, dict):
    return "object"
  return type(value).__name__


def _strip_annotated(tp: Any) -> tuple[Any, list[Any]]:
  meta: list[Any] = []
  while True:
    origin = get_origin(tp)
    if origin is Annotated:
      args = get_args(tp)
      tp, meta = args[0], [*meta, *args[1:]]
      continue
    if hasattr(tp, "__value__"):  # PEP 695 type alias
      tp = tp.__value__
      continue
    if origin is not None and hasattr(origin, "__value__"):  # generic alias of a type alias
      tp = origin.__value__
      continue
    return tp, meta


def _non_none(tp: Any) -> Any:
  if get_origin(tp) in (Union, types.UnionType):
    rest = [a for a in get_args(tp) if a is not type(None)]
    if len(rest) == 1:
      return rest[0]
  return tp


def _resolve(tp: Any, loc: Sequence[str | int]) -> tuple[Any, list[Any], FieldInfo | None]:
  """The annotation and metadata at `loc` inside `tp` (best effort; unknown shapes stop the walk)."""
  meta: list[Any] = []
  info: FieldInfo | None = None
  for part in loc:
    tp, more = _strip_annotated(tp)
    tp = _non_none(tp)
    tp, more2 = _strip_annotated(tp)
    if isinstance(tp, type) and issubclass(tp, BaseModel) and isinstance(part, str):
      found = tp.model_fields.get(part) or next((f for f in tp.model_fields.values() if f.alias == part), None)
      if found is None:
        return None, [], None
      info = found
      tp, meta = found.annotation, list(found.metadata)
      continue
    origin = get_origin(tp)
    if origin in (list, tuple, set, frozenset, Sequence) and isinstance(part, int):
      args = get_args(tp)
      tp, meta, info = (args[0] if args else Any), [], None
      continue
    if origin is dict:
      args = get_args(tp)
      tp, meta, info = (args[1] if len(args) == 2 else Any), [], None
      continue
    return None, [], None
  tp, more = _strip_annotated(tp)
  return tp, [*meta, *more], info


def _expected_name(tp: Any) -> str:
  tp = _non_none(_strip_annotated(tp)[0])
  tp = _strip_annotated(tp)[0]
  if tp is str:
    return "string"
  if tp is bool:
    return "boolean"
  if tp is int:
    return "int"
  if tp is float:
    return "number"
  if get_origin(tp) is Literal:
    return "literal"
  if get_origin(tp) in (list, tuple):
    return "array"
  if isinstance(tp, type) and issubclass(tp, BaseModel) or get_origin(tp) is dict or tp is dict:
    return "object"
  return "unknown"


def _literal_values(tp: Any) -> list[Any] | None:
  tp = _non_none(_strip_annotated(tp)[0])
  tp = _strip_annotated(tp)[0]
  if get_origin(tp) is Literal:
    return list(get_args(tp))
  return None


def _json(value: Any) -> str:
  from api.common.js_json import js_stringify

  try:
    return js_stringify(value)
  except TypeError:
    return str(value)


def issues_of(error: ValidationError, schema: Any = None) -> list[ZodIssue]:
  """Zod issues for a pydantic ValidationError raised by validating against `schema`."""
  out: list[ZodIssue] = []
  for err in error.errors(include_url=False):
    kind = err["type"]
    loc: list[str | int] = [p for p in err["loc"] if isinstance(p, int) or not _is_tag(p)]
    ctx = err.get("ctx") or {}
    tp, meta, _ = _resolve(schema, loc) if schema is not None else (None, [], None)
    type_message = next((m.message for m in meta if isinstance(m, TypeMessage)), None)
    if kind in _ZOD_CODES:
      out.append(ZodIssue(kind, [*loc, *ctx.get("zod_path", [])], err["msg"]))
      continue
    if kind == "missing":
      expected = _expected_name(tp) if tp is not None else "unknown"
      if expected == "literal":
        values = _literal_values(tp) or []
        out.append(ZodIssue("invalid_value", loc, type_message or _options_message(values)))
      else:
        out.append(ZodIssue("invalid_type", loc, type_message or f"Invalid input: expected {expected}, received undefined"))
      continue
    if kind in _TYPE_NAMES or kind in ("int_from_float", "int_parsing", "float_parsing", "bool_parsing", "string_sub_type"):
      expected = _TYPE_NAMES.get(kind, "int" if kind.startswith("int") else "number" if kind.startswith("float") else "boolean")
      if expected == "object" and tp is not None and _expected_name(tp) != "object":
        expected = _expected_name(tp)
      out.append(ZodIssue("invalid_type", loc, type_message or f"Invalid input: expected {expected}, received {_received(err.get('input'))}"))
      continue
    if kind in ("literal_error", "enum"):
      values = (_literal_values(tp) if tp is not None else None) or []
      out.append(ZodIssue("invalid_value", loc, type_message or _options_message(values)))
      continue
    # The issue's kind comes from the pydantic error type, never from the raw input: a coerced number arrives as
    # the query string it was coerced from.
    if kind in ("string_too_short", "too_short"):
      out.append(ZodIssue("too_small", loc, _too_small(ctx.get("min_length", 0), True, "" if kind.startswith("string") else _collection(err.get("input")))))
      continue
    if kind in ("string_too_long", "too_long"):
      out.append(ZodIssue("too_big", loc, _too_big(ctx.get("max_length", 0), True, "" if kind.startswith("string") else _collection(err.get("input")))))
      continue
    if kind in ("greater_than", "greater_than_equal"):
      out.append(ZodIssue("too_small", loc, _too_small(ctx.get("gt", ctx.get("ge", 0)), kind.endswith("equal"), 0)))
      continue
    if kind in ("less_than", "less_than_equal"):
      out.append(ZodIssue("too_big", loc, _too_big(ctx.get("lt", ctx.get("le", 0)), kind.endswith("equal"), 0)))
      continue
    if kind == "string_pattern_mismatch":
      out.append(ZodIssue("invalid_format", loc, f"Invalid string: must match pattern /{ctx.get('pattern', '')}/"))
      continue
    if kind == "multiple_of":
      out.append(ZodIssue("not_multiple_of", loc, f"Invalid number: must be a multiple of {ctx.get('multiple_of')}"))
      continue
    if kind == "extra_forbidden":
      out.append(ZodIssue("unrecognized_keys", loc[:-1], f'Unrecognized key: "{loc[-1]}"'))
      continue
    if kind in ("union_tag_invalid", "union_tag_not_found"):
      out.append(ZodIssue("invalid_union", loc, "Invalid input"))
      continue
    if kind in ("value_error", "assertion_error"):
      message = str(ctx.get("error") or err["msg"]).removeprefix("Value error, ").removeprefix("Assertion failed, ")
      out.append(ZodIssue("custom", loc, message))
      continue
    out.append(ZodIssue("custom", loc, err["msg"]))
  return out


def _collection(value: Any) -> Any:
  """A stand-in of the collection kind a too_short/too_long error is about (a set, else an array)."""
  return set() if isinstance(value, set | frozenset) else []


def _options_message(values: list[Any]) -> str:
  if len(values) == 1:
    return f"Invalid input: expected {_json(values[0])}"
  return "Invalid option: expected one of " + "|".join(_json(v) for v in values)


def _is_tag(part: str) -> bool:
  # pydantic's union member / validator tags in loc ('function-after[...]', 'str', 'literal[...]', 'list[...]').
  return part.startswith(
    ("function-", "literal[", "list[", "union[", "nullable[", "default[", "lax-", "json-or-python[", "is-instance[", "chain[")
  ) or part in {
    "str",
    "int",
    "float",
    "bool",
    "none",
  }


# ── Parse ────────────────────────────────────────────────────────────────────────────────────────────────────


@cache
def _adapter(schema: Any) -> TypeAdapter[Any]:
  if _is_model(schema):
    return TypeAdapter(schema)
  try:
    return TypeAdapter(schema, config=ConfigDict(strict=True))
  except PydanticUserError:  # wraps a model, which brings its own config
    return TypeAdapter(schema)


def _is_model(schema: Any) -> bool:
  return isinstance(schema, type) and issubclass(schema, BaseModel)


def parse(schema: Any, raw: Any) -> Any:
  """schema.parse(raw): the validated value (a model instance for a ZodModel), or ZodValidationError. An object
  with a `zod_parse(raw)` method (a wrapper such as sparse_patch_body) parses itself."""
  custom = getattr(schema, "zod_parse", None)
  if callable(custom) and not _is_model(schema):
    return custom(raw)
  try:
    if _is_model(schema):
      return schema.model_validate(raw)
    return _adapter(schema).validate_python(raw)
  except ValidationError as e:
    raise ZodValidationError(issues_of(e, schema)) from e


def safe_parse(schema: Any, raw: Any) -> SafeParseResult[Any]:
  try:
    return SafeParseResult(success=True, data=parse(schema, raw))
  except ZodValidationError as e:
    return SafeParseResult(success=False, error=e)


def zod_output(value: Any) -> Any:
  """The plain JSON-shaped value Zod's parse returns: keys the caller left out are absent unless the schema gives
  them a default (a `None` default is how an optional key is spelled here)."""
  if isinstance(value, BaseModel):
    out: dict[str, Any] = {}
    fields = type(value).model_fields
    for name, info in fields.items():
      key = info.alias or name
      if name in value.model_fields_set or info.default_factory is not None or info.default is not None:
        out[key] = zod_output(getattr(value, name))
    for name, extra in (value.model_extra or {}).items():
      out[name] = zod_output(extra)
    return out
  if isinstance(value, list | tuple):
    return [zod_output(v) for v in value]
  if isinstance(value, dict):
    return {k: zod_output(v) for k, v in value.items()}
  return value


__all__ = [
  "OMIT",
  "UNDEFINED",
  "RefineCtx",
  "transform",
  "SafeParseResult",
  "TypeMessage",
  "ZBool",
  "ZCoerceInt",
  "ZCoerceNumber",
  "ZInt",
  "ZNumber",
  "ZString",
  "ZodIssue",
  "ZodModel",
  "ZodValidationError",
  "email",
  "gt",
  "gte",
  "guid",
  "int_check",
  "issues_of",
  "length",
  "lt",
  "lte",
  "max_len",
  "min_len",
  "multiple_of",
  "parse",
  "refine",
  "compile_js_regex",
  "js_regex",
  "regex",
  "safe_parse",
  "trim",
  "url",
  "uuid",
  "zod_issue",
  "zod_output",
]
