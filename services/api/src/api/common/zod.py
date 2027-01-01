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
- Money (`ZMoney`) is validated as the double Zod saw, and every check and refinement compares that double; the
  parsed object holds it as a Decimal (`api.money.from_double`, the shortest round-trip digits), converted once
  when the outermost parse finishes (`ZodModel._zod_money`), so services get Decimal amounts (PLAN Money).
"""

import math
import re
import types
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cache
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, NoReturn, Union, get_args, get_origin

from pydantic import (
  AfterValidator,
  BaseModel,
  BeforeValidator,
  ConfigDict,
  PlainSerializer,
  PlainValidator,
  PydanticUserError,
  SerializationInfo,
  Strict,
  TypeAdapter,
  ValidationError,
  WrapValidator,
  model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_core import InitErrorDetails, PydanticCustomError

from api.common.port_stub import PortStub
from api.money import from_double, to_double

type ZodCode = Literal[
  "invalid_type", "too_small", "too_big", "invalid_format", "invalid_value", "not_multiple_of", "unrecognized_keys", "invalid_union", "custom"
]
type Path = list[str | int]

_ZOD_CODES = {"invalid_type", "too_small", "too_big", "invalid_format", "invalid_value", "not_multiple_of", "unrecognized_keys", "invalid_union", "custom"}


@dataclass(frozen=True, slots=True)
class ZodIssue:
  """One Zod issue. `params` carries the issue's other fields, as Zod 4 names them, for readers that render their
  own message (lib/errors/refusal.ts swedishReason): `expected` (invalid_type), `minimum`/`maximum`, `inclusive` and
  `origin` (too_small/too_big), `values` (invalid_value), `format` (invalid_format) and `keys` (unrecognized_keys).
  It is not part of the issue's equality: Zod's code, path and message are what the parity tests compare."""

  code: str
  path: Path
  message: str
  params: dict[str, Any] = field(default_factory=dict, compare=False)


class ZodValidationError(Exception):
  """`skipped`: the refinements of an already failed body that stopped early (`_run_refines`), as
  `(reason, refinement)` with reason "stub" (it reached an unported PortStub) or "error" (it could not read the
  partial object). The issues they added before stopping are kept; the ones they would have added after are not, so
  `issues` is then a prefix-preserving subset of Zod's."""

  def __init__(self, issues: list[ZodIssue], skipped: Sequence[tuple[str, str]] = ()) -> None:
    super().__init__("; ".join(i.message for i in issues))
    self.issues = issues
    self.skipped = tuple(skipped)


@dataclass(frozen=True, slots=True)
class SafeParseResult[T]:
  success: bool
  data: T | None = None
  error: ZodValidationError | None = None


def zod_issue(code: str, message: str, *, path: Sequence[str | int] = (), abort: bool = False, **params: Any) -> PydanticCustomError:
  """A validation failure carrying Zod's code and message (ctx.addIssue). `path` is relative to where it is raised
  (a model validator uses it for `path: ['field']`); `params` are the issue's other fields (ZodIssue.params).
  `abort`: a refinement's `abort: true` (the issue does not continue, so the object's refinements do not run)."""
  ctx: dict[str, Any] = {"zod_path": list(path), "zod_params": params}
  if abort:
    ctx["zod_abort"] = True
  return PydanticCustomError(code, message, ctx)


class ZodModel(BaseModel):
  """z.object(): unknown keys stripped, no coercion. A field whose transform returned `UNDEFINED` (Zod's
  `.transform(v => v || undefined)`) reads as None and is absent from the parse output, as the key is in Zod's.

  Zod 4 keeps going where pydantic stops, and ZodModel follows it:
  - A field's checks (`_Check`: .min, .max, .regex, .refine, ...) all run: after one fails, the later ones still
    report their issues (a transform or a type failure ends the chain).
  - The object's refinements (`@zod_refine` methods, .refine/.superRefine) run after a field failed with a
    continuable issue (a check, not a type, enum or union failure), on the values the fields parsed to so far,
    and their issues follow the field issues. They all run, in declaration order, base class first.
  - Transforms (plain `@model_validator(mode="after")` methods) run only on a fully valid object, after the
    refinements, as Zod's pipe aborts on any issue.
  """

  model_config = ConfigDict(strict=True, extra="ignore")
  __zod_refines__: ClassVar[tuple[Callable[[Any], Any], ...]] = ()

  @classmethod
  def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
    super().__pydantic_init_subclass__(**kwargs)
    names: dict[str, None] = {}
    for klass in reversed(cls.__mro__):
      for name, value in vars(klass).items():
        if getattr(value, "__zod_refine__", False):
          names.setdefault(name, None)
    cls.__zod_refines__ = tuple(getattr(cls, name) for name in names if getattr(getattr(cls, name), "__zod_refine__", False))

  # Declared first, so it wraps the field validation only: it sees field issues, never a refinement's.
  @model_validator(mode="wrap")
  @classmethod
  def _zod_fields(cls, data: Any, handler: Callable[[Any], Any]) -> Any:
    try:
      return handler(data)
    except ValidationError as e:
      errors = _continue_checks(cls, e.errors(include_url=False), data)
      if cls.__zod_refines__ and isinstance(data, dict) and all(_continuable(err) for err in errors):
        errors += _run_refines(cls._zod_partial(data), cls.__zod_refines__, partial=True)
      _raise(cls.__name__, errors)

  @model_validator(mode="after")
  def _zod_object_checks(self) -> Any:
    for name in list(self.model_fields_set):
      if getattr(self, name, None) is UNDEFINED:
        object.__setattr__(self, name, None)
        self.model_fields_set.discard(name)
    errors = _run_refines(self, type(self).__zod_refines__, partial=False)
    if errors:
      _raise(type(self).__name__, errors)
    return self

  # Declared last, so it wraps this class's field validation, refinements and _zod_object_checks (a subclass's own
  # `mode="after"` transforms run outside it, on the converted object).
  @model_validator(mode="wrap")
  @classmethod
  def _zod_money(cls, data: Any, handler: Callable[[Any], Any]) -> Any:
    token = _DEPTH.set(_DEPTH.get() + 1)
    try:
      obj = handler(data)
    finally:
      _DEPTH.reset(token)
    if _DEPTH.get() == 0:
      _money_model(obj)
    return obj

  @classmethod
  def _zod_partial(cls, data: dict[str, Any]) -> Any:
    """The object as Zod's refinements see it after a continuable field failure: each field's parsed value, the
    value a failed check saw for a failed field (nested objects and arrays built the same way), defaults for
    absent keys."""
    values: dict[str, Any] = {}
    for name, info in cls.model_fields.items():
      key = info.alias or name
      if key in data:
        value = _partial(_field_type(info), data[key])
        if value is not UNDEFINED:
          values[name] = value
    return cls.model_construct(_fields_set=set(values), **values)


# How many ZodModel/parse validations enclose the current one: amounts become Decimal when the outermost ends, so
# every refinement (an enclosing object's too) compares the doubles Zod compared.
_DEPTH: ContextVar[int] = ContextVar("_ZOD_DEPTH", default=0)


def is_money(tp: Any) -> bool:
  """Whether `tp` (through Annotated, type aliases and an Optional) is a `ZMoney` scalar."""
  if get_origin(tp) is Annotated:
    base, *meta = get_args(tp)
    return any(m is MONEY for m in meta) or is_money(base)
  if hasattr(tp, "__value__"):
    return is_money(tp.__value__)
  origin = get_origin(tp)
  if origin is not None and hasattr(origin, "__value__"):
    return is_money(origin.__value__)
  return any(is_money(member) for member in _union_members(tp))


def _to_money(tp: Any, value: Any) -> Any:
  """`value` (validated as `tp`) with its amounts as Decimal: models, arrays and records walked."""
  if isinstance(value, BaseModel):
    _money_model(value)
    return value
  if isinstance(value, bool) or value is None:
    return value
  if isinstance(value, int | float):
    return from_double(float(value)) if is_money(tp) else value
  if isinstance(value, list | dict):
    base = _base(tp)
    args = get_args(base)
    if isinstance(value, list) and get_origin(base) in (list, tuple):
      return [_to_money(args[0] if args else Any, item) for item in value]
    if isinstance(value, dict) and get_origin(base) is dict:
      return {k: _to_money(args[1] if len(args) == 2 else Any, v) for k, v in value.items()}
  return value


def _money_model(obj: Any) -> None:
  if not isinstance(obj, BaseModel):
    return
  for name, info in type(obj).model_fields.items():
    value = getattr(obj, name, None)
    converted = _to_money(_field_type(info), value)
    if converted is not value:
      object.__setattr__(obj, name, converted)


def zod_refine[F: Callable[..., Any]](fn: F) -> F:
  """A .refine()/.superRefine() on a ZodModel (an instance method that raises through RefineCtx)."""
  fn.__zod_refine__ = True  # type: ignore[attr-defined]
  return fn


class _Check(AfterValidator):
  """A Zod check on a field (.min, .max, .regex, .email, .refine, ...). Its issue carries the check (`zod_check`)
  and the value it saw (`zod_value`), so ZodModel can run the checks after it and the object's refinements."""


def _check(fn: Callable[[Any], Any], *, length: bool = False, cap: bool = False) -> AfterValidator:
  """`length`: a .min/.max/.length check, which Zod runs on anything with a length even after the value failed its
  type (the check's `when`), so a string given for an array still reports the array's bounds. `cap`: it sets an upper bound, and
  zod 4.6 refuses an array over its bound before parsing an item (capSize): that issue is the only one, and it aborts."""

  def run(value: Any) -> Any:
    try:
      return fn(value)
    except PydanticCustomError as e:
      ctx = dict(e.context or {})
      ctx["zod_check"] = id(check)
      ctx["zod_value"] = value
      if cap and e.type == "too_big" and isinstance(value, list):
        ctx["zod_abort"] = True
      raise PydanticCustomError(e.type, e.message_template, ctx) from None

  check = _Check(run)
  object.__setattr__(check, "length_check", length)
  object.__setattr__(check, "cap_check", cap)
  return check


def union_branch[F: Callable[..., Any]](fn: F) -> F:
  """Marks a field validator that is a z.union (`<schema>.or(z.literal(''))`): a wrong type or a missing key is
  the union's invalid_union "Invalid input", not the first branch's type issue."""
  fn.__zod_union__ = True  # type: ignore[attr-defined]
  return fn


def _is_union_branch(item: Any) -> bool:
  return isinstance(item, AfterValidator) and getattr(item.func, "__zod_union__", False)


class OneOf(BeforeValidator):
  """z.union of literals / z.enum / z.literal with the schema's own issue (`one_of` in api_schemas._shared). Zod
  raises that issue for a missing key and a wrong type too, not only for a value outside the options."""

  def __init__(self, func: Callable[[Any], Any], options: tuple[Any, ...], message: str, code: str) -> None:
    super().__init__(func)
    object.__setattr__(self, "options", options)
    object.__setattr__(self, "message", message)
    object.__setattr__(self, "code", code)


# Pydantic error types that stand for a Zod check failure (continuable); everything else (a type, literal, enum,
# union or key failure) aborts the object's refinements.
_CONTINUABLE = {
  "unrecognized_keys",
  "extra_forbidden",
  "too_small",
  "too_big",
  "invalid_format",
  "not_multiple_of",
  "custom",
  "string_too_short",
  "string_too_long",
  "too_short",
  "too_long",
  "greater_than",
  "greater_than_equal",
  "less_than",
  "less_than_equal",
  "string_pattern_mismatch",
  "multiple_of",
  "value_error",
  "assertion_error",
}


def enum_record(values: Sequence[Any]) -> WrapValidator:
  """z.record / z.partialRecord keyed by an enum (Zod 4.6): the record owns exactly those keys, so another key is one
  continuable unrecognized_keys issue on the record after the values' issues, not an invalid_key. The values are
  validated, and come out, in the enum's order, as Zod walks the enum."""

  def run(value: Any, handler: Callable[[Any], Any]) -> Any:
    if not isinstance(value, dict):
      return handler(value)
    known = {key: value[key] for key in values if key in value}
    unknown = [key for key in value if key not in known]
    if not unknown:
      return handler(known)
    errors: list[Any] = []
    try:
      handler(known)
    except ValidationError as e:
      errors = e.errors(include_url=False)
    message = ("Unrecognized keys: " if len(unknown) > 1 else "Unrecognized key: ") + ", ".join(_json(key) for key in unknown)
    errors.append({"type": "unrecognized_keys", "loc": (), "msg": message, "input": value, "ctx": {"zod_path": [], "zod_params": {"keys": unknown}}})
    _raise("record", errors)

  return WrapValidator(run)


def _continuable(err: Any) -> bool:
  # .int() is the one check whose issue aborts (continue: false): its invalid_type stops the field's chain and
  # the object's refinements, as a type failure does.
  return err["type"] in _CONTINUABLE and "[key]" not in err["loc"] and not (err.get("ctx") or {}).get("zod_abort")


def _raise(title: str, errors: list[Any]) -> NoReturn:
  raise ValidationError.from_exception_data(
    title,
    [
      InitErrorDetails(type=PydanticCustomError(err["type"], err["msg"], dict(err.get("ctx") or {})), loc=tuple(err["loc"]), input=err.get("input"))
      for err in errors
    ],
  )


# The RefineCtx objects a running refinement created (so a refinement that stops early keeps the issues it added).
_REFINE_CTXS: ContextVar[list["RefineCtx"] | None] = ContextVar("_REFINE_CTXS", default=None)
# The refinements of the current parse that stopped early (ZodValidationError.skipped).
_SKIPPED: ContextVar[list[tuple[str, str]] | None] = ContextVar("_SKIPPED", default=None)


def _run_refines(obj: Any, refines: Sequence[Callable[[Any], Any]], *, partial: bool) -> list[Any]:
  errors: list[Any] = []
  for fn in refines:
    created: list[RefineCtx] = []
    token = _REFINE_CTXS.set(created)
    try:
      fn(obj)
    except ValidationError as e:
      errors += e.errors(include_url=False)
    except PydanticCustomError as e:
      errors.append({"type": e.type, "loc": (), "msg": e.message(), "input": None, "ctx": e.context})
    except (AttributeError, TypeError, KeyError, IndexError, ValueError, PortStub) as e:
      # On a body that already failed, a refinement that stops early keeps the issues it added before it stopped:
      # it reached another module's unported code (PortStub: the 400 stands either way, the rest of its issues come
      # once the owner ports the function, DECISIONS), or it read a value only a passing check guarantees. Zod
      # would have run it to the end; the parse records it in ZodValidationError.skipped.
      if not partial:
        raise
      for ctx in created:
        errors += ctx.errors()
      skipped = _SKIPPED.get()
      if skipped is not None:
        skipped.append(("stub" if isinstance(e, PortStub) else "error", getattr(fn, "__qualname__", repr(fn))))
    finally:
      _REFINE_CTXS.reset(token)
  return errors


def _field_type(info: FieldInfo) -> Any:
  return Annotated[info.annotation, *info.metadata] if info.metadata else info.annotation


@cache
def _field_adapter(tp: Any) -> TypeAdapter[Any]:
  try:
    return TypeAdapter(tp, config=ConfigDict(strict=True))
  except PydanticUserError:
    return TypeAdapter(tp)


def _partial(tp: Any, raw: Any) -> Any:
  try:
    return _field_adapter(tp).validate_python(raw)
  except ValidationError as e:
    errors = e.errors(include_url=False)
  own = [err for err in errors if not [p for p in err["loc"] if not (isinstance(p, str) and _is_tag(p))]]
  if own and all("zod_value" in (err.get("ctx") or {}) for err in own):
    return own[0]["ctx"]["zod_value"]
  base = _base(tp)
  if _is_model(base) and issubclass(base, ZodModel) and isinstance(raw, dict):
    return base._zod_partial(raw)
  origin = get_origin(base)
  if origin in (list, tuple) and isinstance(raw, list):
    args = get_args(base)
    return [_partial(args[0] if args else Any, item) for item in raw]
  if origin is dict and isinstance(raw, dict):
    args = get_args(base)
    return {k: _partial(args[1] if len(args) == 2 else Any, v) for k, v in raw.items()}
  member = _union_member(base, raw)
  if member is not None:
    return _partial(member, raw)
  return raw


def _base(tp: Any) -> Any:
  """`tp` without Annotated, type aliases and an Optional's None."""
  tp = _strip_annotated(tp)[0]
  tp = _non_none(tp)
  return _strip_annotated(tp)[0]


def _union_members(tp: Any) -> list[Any]:
  if get_origin(tp) in (Union, types.UnionType):
    return [a for a in get_args(tp) if a is not type(None)]
  return []


def _union_member(tp: Any, raw: Any) -> Any:
  """The model of a union of models a dict input belongs to (by a Literal field's value, as a tag selects it)."""
  if not isinstance(raw, dict):
    return None
  for member in _union_members(tp):
    model = _base(member)
    if not _is_model(model):
      continue
    for name, info in model.model_fields.items():
      values = _literal_values(info.annotation)
      if values is not None and raw.get(info.alias or name) in values:
        return member
  return None


def _applied(tp: Any) -> list[Any]:
  """The metadata of a scalar type in the order pydantic applies it (inner Annotated levels first)."""
  if get_origin(tp) is Annotated:
    base, *meta = get_args(tp)
    return [*_applied(base), *meta]
  if hasattr(tp, "__value__"):
    return _applied(tp.__value__)
  origin = get_origin(tp)
  if origin is not None and hasattr(origin, "__value__"):
    return _applied(origin.__value__)
  members = _union_members(tp)
  if len(members) == 1:
    return _applied(members[0])
  return []


def _chain_at(root: Any, loc: Sequence[Any]) -> list[Any] | None:
  """The check chain of the scalar at `loc` below `root` (a model's own fields, through arrays and records), or
  None where the walk reaches a nested object (whose own ZodModel continued its checks)."""
  tp = root
  parts = [p for p in loc if not (isinstance(p, str) and _is_tag(p))]
  for i, part in enumerate(parts):
    base = _base(tp)
    if _is_model(base):
      if i > 0 or not isinstance(part, str):
        return None
      info = base.model_fields.get(part) or next((f for f in base.model_fields.values() if f.alias == part), None)
      if info is None:
        return None
      tp = _field_type(info)
      continue
    origin = get_origin(base)
    if origin in (list, tuple, set, frozenset) and isinstance(part, int):
      args = get_args(base)
      tp = args[0] if args else Any
      continue
    if origin is dict:
      args = get_args(base)
      tp = args[1] if len(args) == 2 else Any
      continue
    return None
  if _is_model(_base(tp)):
    return None
  return _applied(tp)


def _length_checks_after_type_failure(root: Any, err: Any) -> list[Any]:
  chain = _chain_at(root, err["loc"])
  if not chain or any(_is_union_branch(item) or isinstance(item, OneOf) for item in chain):
    return []
  out: list[Any] = []
  for item in chain:
    if isinstance(item, _Check):
      if not getattr(item, "length_check", False):
        continue
      try:
        item.func(err["input"])
      except PydanticCustomError as e:
        out.append({"type": e.type, "loc": err["loc"], "msg": e.message(), "input": err["input"], "ctx": e.context})
    elif isinstance(item, AfterValidator | PlainValidator):
      break
  return out


def _continue_checks(root: Any, errors: list[Any], data: Any) -> list[Any]:
  """Zod runs a field's later checks after one failed: append their issues after the failed check's. An array
  whose items failed still runs its own .min/.max (pydantic skips them once an item failed)."""
  return _container_checks(root, _field_checks(root, errors), data)


def _clean(loc: Sequence[Any]) -> tuple[Any, ...]:
  return tuple(p for p in loc if not (isinstance(p, str) and _is_tag(p)))


def _container_checks(root: Any, errors: list[Any], data: Any) -> list[Any]:
  model = _is_model(_base(root))
  failed_items: dict[tuple[Any, ...], int] = {}  # container loc -> index of its last error
  whole: set[tuple[Any, ...]] = set()
  for i, err in enumerate(errors):
    loc = _clean(err["loc"])
    prefix = loc[:1] if model else ()
    if len(loc) > len(prefix) and isinstance(loc[len(prefix)], int) and "[key]" not in loc:
      failed_items[prefix] = i
    elif loc == prefix:
      whole.add(prefix)
  inserts: dict[int, list[Any]] = {}
  capped: set[tuple[Any, ...]] = set()  # arrays over their bound: Zod never parsed their items
  for prefix, last in failed_items.items():
    if prefix in whole:
      continue
    if model:
      info = _base(root).model_fields.get(prefix[0]) or next((f for f in _base(root).model_fields.values() if f.alias == prefix[0]), None)
      raw = data.get(prefix[0]) if isinstance(data, dict) else None
      chain = _applied(_field_type(info)) if info is not None else []
    else:
      raw, chain = data, _applied(root)
    if not isinstance(raw, list):
      continue
    over = _over_cap(chain, raw)
    if over is not None:
      capped.add(prefix)
      inserts[last] = [{"type": over.type, "loc": prefix, "msg": over.message(), "input": raw, "ctx": over.context}]
      continue
    extra: list[Any] = []
    for item in chain:
      if isinstance(item, _Check):
        try:
          item.func(raw)
        except PydanticCustomError as e:
          extra.append({"type": e.type, "loc": prefix, "msg": e.message(), "input": raw, "ctx": e.context})
      elif isinstance(item, AfterValidator | PlainValidator):
        break
    if extra:
      inserts[last] = extra
  if not inserts:
    return errors
  out: list[Any] = []
  for i, err in enumerate(errors):
    loc = _clean(err["loc"])
    if not any(len(loc) > len(prefix) and loc[: len(prefix)] == prefix for prefix in capped):
      out.append(err)
    out += inserts.get(i, [])
  return out


def _over_cap(chain: list[Any], raw: list[Any]) -> PydanticCustomError | None:
  """sizeCaps: the first of an array's leading length checks whose upper bound it exceeds."""
  for item in chain:
    if not isinstance(item, _Check):
      if isinstance(item, AfterValidator | PlainValidator):
        break
      continue
    if not getattr(item, "length_check", False):
      break
    if getattr(item, "cap_check", False):
      try:
        item.func(raw)
      except PydanticCustomError as e:
        if e.type == "too_big":
          return e
  return None


def _field_checks(root: Any, errors: list[Any]) -> list[Any]:
  out: list[Any] = []
  for err in errors:
    out.append(err)
    ctx = err.get("ctx") or {}
    if err["type"] in _TYPE_NAMES and isinstance(err.get("input"), str | list):
      out += _length_checks_after_type_failure(root, err)
      continue
    if "zod_check" not in ctx or not _continuable(err):
      continue
    chain = _chain_at(root, err["loc"])
    if not chain:
      continue
    at = next((i for i, item in enumerate(chain) if id(item) == ctx["zod_check"]), None)
    if at is None:
      continue
    value = ctx["zod_value"]
    for item in chain[at + 1 :]:
      if isinstance(item, _Check):
        try:
          value = item.func(value)
        except PydanticCustomError as e:
          out.append({"type": e.type, "loc": err["loc"], "msg": e.message(), "input": err.get("input"), "ctx": e.context})
          if e.type not in _CONTINUABLE:
            break
      elif isinstance(item, BeforeValidator | WrapValidator) or not isinstance(item, AfterValidator | PlainValidator):
        continue  # ran before the chain (Before), wraps it (Wrap), or is not a validator (Strict, a message)
      else:
        break  # a transform: Zod's pipe stops at the first issue
  return out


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
# The type of UNDEFINED, for a return or field that can be JS `undefined` (kept apart from None, `null`).
type Undefined = _Undefined


def transform(fn: Callable[[Any], Any]) -> AfterValidator:
  """.transform(fn) on a field; `fn` may return UNDEFINED to drop the key."""
  return AfterValidator(fn)


class RefineCtx:
  """ctx.addIssue() of a .superRefine()/.refine() on an object: collect every issue, then `done()` raises them
  together (Zod reports all of them, in order)."""

  def __init__(self) -> None:
    self.issues: list[tuple[str, str, tuple[str | int, ...]]] = []
    created = _REFINE_CTXS.get()
    if created is not None:
      created.append(self)

  def errors(self) -> list[dict[str, Any]]:
    """The issues added so far, as ValidationError.errors() entries."""
    return [{"type": code, "loc": path, "msg": message, "input": None, "ctx": {"zod_path": []}} for code, message, path in self.issues]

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
    raise zod_issue("invalid_type", "Invalid input: expected number, received number", expected="number")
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
  if isinstance(value, list | dict):
    return js_to_number(_js_string_of(value))
  return value


def _js_string_of(value: Any) -> str:
  """String(value) of a parsed JSON value, as ToPrimitive gives it to Number()."""
  from api.common.js_json import js_number

  if value is None:
    return ""
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int | float):
    return js_number(value)
  if isinstance(value, str):
    return value
  if isinstance(value, list):
    return ",".join("" if v is None else _js_string_of(v) for v in value)
  return "[object Object]"


# Zod 4.4.3 (Accounted's lockfile) reports ±Infinity as "received number"; later Zod releases say "received
# Infinity". The pinned version is the oracle.
def _not_nan(value: float) -> float:
  if math.isnan(value):
    raise zod_issue("invalid_type", "Invalid input: expected number, received NaN", expected="number")
  if math.isinf(value):
    raise zod_issue("invalid_type", "Invalid input: expected number, received number", expected="number")
  return value


def _js_int(value: float) -> int:
  if not value.is_integer():
    raise zod_issue("invalid_type", "Invalid input: expected int, received number", expected="int")
  return int(value)


MAX_SAFE_INTEGER = 2**53 - 1


def _unsafe_int(value: float, message: str | None = None) -> None:
  """The rest of Zod 4's .int() (format safeint): an integer outside Number.isSafeInteger is a continuable
  too_big/too_small with origin int, so the field's own .min/.max still report after it. An exact Python int above
  2**53 is one JS would have rounded to an unsafe number too."""
  if value > MAX_SAFE_INTEGER:
    raise zod_issue("too_big", message or f"Too big: expected int to be <={MAX_SAFE_INTEGER}", maximum=MAX_SAFE_INTEGER, inclusive=True, origin="int")
  if value < -MAX_SAFE_INTEGER:
    raise zod_issue("too_small", message or f"Too small: expected int to be >={-MAX_SAFE_INTEGER}", minimum=-MAX_SAFE_INTEGER, inclusive=True, origin="int")


def _safe_int(value: Any) -> Any:
  _unsafe_int(value)
  return value


type ZString = Annotated[str, Strict()]
# z.coerce.number() and z.coerce.number().int() (query strings).
type ZCoerceNumber = Annotated[float, BeforeValidator(_coerce_number), Strict(), AfterValidator(_not_nan)]
type ZCoerceInt = Annotated[float, BeforeValidator(_coerce_number), Strict(), AfterValidator(_not_nan), _check(_js_int), _check(_safe_int)]
type ZNumber = Annotated[float, Strict(), AfterValidator(_finite)]


class _Money:
  """Metadata marking a number as an amount (`ZMoney`)."""

  __slots__ = ()

  def __repr__(self) -> str:
    return "MONEY"


MONEY = _Money()


def _money_out(value: Any, info: SerializationInfo) -> Any:
  """model_dump: the Decimal as is; JSON: the number Zod's output carried (lossless for a from_double value)."""
  if info.mode_is_json() and isinstance(value, Decimal):
    return to_double(value)
  return value


# An amount: z.number() while validating (its checks and the object's refinements see the double JS compared), a
# Decimal in the parsed object. Statically it is the Decimal the caller reads; a refinement that does arithmetic on
# it next to a double goes through `api.money.to_double`, which is the identity on the double it holds at that point.
if TYPE_CHECKING:
  type ZMoney = Decimal
else:
  type ZMoney = Annotated[float, Strict(), AfterValidator(_finite), MONEY, PlainSerializer(_money_out)]
type ZInt = Annotated[int, BeforeValidator(_integral), Strict(), _check(_safe_int)]
type ZBool = Annotated[bool, Strict()]
# z.literal(true): a plain Literal[True] would take the number 1, which equals True in Python.
type ZTrue = Annotated[Literal[True], BeforeValidator(lambda v: v if isinstance(v, bool) else None)]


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
    return js_length(value)
  return len(value)


def _size(value: Any) -> int:
  """What zod 4.6 measures: code points of a string (codePointLength), items of an array."""
  return len(value)


def min_len(n: int, message: str | None = None) -> AfterValidator:
  """.min(n) on a string or an array."""

  def check(value: Any) -> Any:
    if _size(value) < n:
      raise zod_issue("too_small", message or _too_small(n, True, value), minimum=n, inclusive=True, origin=_kind(value))
    return value

  return _check(check, length=True)


def max_len(n: int, message: str | None = None) -> AfterValidator:
  def check(value: Any) -> Any:
    if _size(value) > n:
      raise zod_issue("too_big", message or _too_big(n, True, value), maximum=n, inclusive=True, origin=_kind(value))
    return value

  return _check(check, length=True, cap=True)


def length(n: int, message: str | None = None) -> AfterValidator:
  def check(value: Any) -> Any:
    size = _size(value)
    if size > n:
      raise zod_issue("too_big", message or _too_big(n, True, value).replace("<=", "exactly "), maximum=n, inclusive=True, origin=_kind(value))
    if size < n:
      raise zod_issue("too_small", message or _too_small(n, True, value).replace(">=", "exactly "), minimum=n, inclusive=True, origin=_kind(value))
    return value

  return _check(check, length=True, cap=True)


def gte(n: float, message: str | None = None) -> AfterValidator:
  """.min(n) / .gte(n) / .nonnegative() on a number."""

  def check(value: Any) -> Any:
    if value < n:
      raise zod_issue("too_small", message or _too_small(n, True, value), minimum=n, inclusive=True, origin="number")
    return value

  return _check(check)


def gt(n: float, message: str | None = None) -> AfterValidator:
  """.gt(n) / .positive()."""

  def check(value: Any) -> Any:
    if value <= n:
      raise zod_issue("too_small", message or _too_small(n, False, value), minimum=n, inclusive=False, origin="number")
    return value

  return _check(check)


def lte(n: float, message: str | None = None) -> AfterValidator:
  def check(value: Any) -> Any:
    if value > n:
      raise zod_issue("too_big", message or _too_big(n, True, value), maximum=n, inclusive=True, origin="number")
    return value

  return _check(check)


def lt(n: float, message: str | None = None) -> AfterValidator:
  def check(value: Any) -> Any:
    if value >= n:
      raise zod_issue("too_big", message or _too_big(n, False, value), maximum=n, inclusive=False, origin="number")
    return value

  return _check(check)


def int_check(message: str | None = None) -> AfterValidator:
  """.int() on a z.number() (ZInt already is one; this is for a ZNumber that needs its own message)."""

  def check(value: Any) -> Any:
    if isinstance(value, float) and not value.is_integer():
      raise zod_issue("invalid_type", message or "Invalid input: expected int, received number", expected="int")
    # The safe-integer range of the same check: its issue takes the check's own message too.
    _unsafe_int(value, message)
    return int(value) if isinstance(value, float) else value

  return _check(check)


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

  return _check(check)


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
      raise zod_issue("invalid_format", message or f"Invalid string: must match pattern /{pattern}/", format="regex")
    return value

  return _check(check)


def run_checks(value: Any, *checks: AfterValidator) -> Any:
  """Several checks of one schema inside a hand-written validator (a union branch): all of them run and report,
  as Zod's do, until one aborts."""
  issues: list[PydanticCustomError] = []
  for check in checks:
    try:
      value = check.func(value)
    except PydanticCustomError as e:
      issues.append(e)
      if e.type not in _CONTINUABLE:
        break
  if len(issues) == 1:
    raise issues[0]
  if issues:
    raise ValidationError.from_exception_data("checks", [InitErrorDetails(type=e, loc=(), input=value) for e in issues])
  return value


def refine[T](predicate: Callable[[T], bool], message: str = "Invalid input", *, code: str = "custom") -> AfterValidator:
  """.refine(fn, message) on a field."""

  def check(value: T) -> T:
    if not predicate(value):
      raise zod_issue(code, message)
    return value

  return _check(check)


# Zod 4's formats.
_UUID_RE = compile_js_regex(
  r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$"
)
_GUID_RE = compile_js_regex(r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
_EMAIL_RE = compile_js_regex(r"^(?!\.)(?!.*\.\.)([A-Za-z0-9_'+\-\.]*)[A-Za-z0-9_+-]@([A-Za-z0-9][A-Za-z0-9\-]*\.)+[A-Za-z]{2,}$")


# z.string().datetime(): Zod's regexes.datetime({}) (v4/core/regexes.js dateSource + timeSource), verbatim: ISO 8601 in UTC
# (Z) with seconds, a fraction optional, and only real calendar dates (month lengths, leap years).
_ZOD_LEAP_DAY = r"(?:\d\d[2468][048]|\d\d[13579][26]|\d\d0[48]|[02468][048]00|[13579][26]00)-02-29"
_ZOD_MONTH_DAYS = r"(?:(?:0[13578]|1[02])-(?:0[1-9]|[12]\d|3[01])|(?:0[469]|11)-(?:0[1-9]|[12]\d|30)|(?:02)-(?:0[1-9]|1\d|2[0-8]))"
_ZOD_DATE_SOURCE = rf"(?:{_ZOD_LEAP_DAY}|\d{{4}}-{_ZOD_MONTH_DAYS})"
_ISO_DATETIME = rf"^{_ZOD_DATE_SOURCE}T(?:(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z))$"


def iso_datetime() -> AfterValidator:
  """.datetime() on a string."""
  return regex(_ISO_DATETIME, "Invalid ISO datetime")


def uuid(message: str | None = None) -> AfterValidator:
  """z.string().uuid() / z.uuid(): RFC 9562 variant and version, plus the nil and max UUIDs."""

  def check(value: str) -> str:
    if not _UUID_RE.match(value):
      raise zod_issue("invalid_format", message or "Invalid UUID", format="uuid")
    return value

  return _check(check)


def guid(message: str | None = None) -> AfterValidator:
  def check(value: str) -> str:
    if not _GUID_RE.match(value):
      raise zod_issue("invalid_format", message or "Invalid GUID", format="guid")
    return value

  return _check(check)


def email(message: str | None = None) -> AfterValidator:
  """z.string().email(): Zod 4's default (Gmail-like) email pattern."""

  def check(value: str) -> str:
    if not _EMAIL_RE.match(value):
      raise zod_issue("invalid_format", message or "Invalid email address", format="email")
    return value

  return _check(check)


def url(message: str | None = None) -> AfterValidator:
  """z.string().url(): `new URL(value.trim())` must not throw (any scheme)."""
  from api.common.whatwg_url import url_parses

  def check(value: str) -> str:
    if not url_parses(js_trim(value)):
      raise zod_issue("invalid_format", message or "Invalid URL", format="url")
    return value

  return _check(check)


# String.prototype.trim's characters: WhiteSpace (with U+FEFF) and LineTerminator. Python's str.strip() differs:
# it strips U+001C-U+001F and U+0085 and keeps U+FEFF (pinned against Node by parity/platform/js_trim).
_JS_WS = " \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def js_length(value: str) -> int:
  """String.prototype.length: UTF-16 units."""
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


def js_trim(value: str) -> str:
  """String.prototype.trim()."""
  return value.strip(_JS_WS)


def js_trim_start(value: str) -> str:
  """String.prototype.trimStart()."""
  return value.lstrip(_JS_WS)


def trim() -> BeforeValidator:
  """.trim(): runs before the string's checks. A non-string is left for the type check."""
  return BeforeValidator(lambda v: js_trim(v) if isinstance(v, str) else v)


# ── Issues ───────────────────────────────────────────────────────────────────────────────────────────────────

_TYPE_NAMES = {
  "string_type": "string",
  "float_type": "number",
  "int_type": "number",
  "bool_type": "boolean",
  "list_type": "array",
  "tuple_type": "array",
  "set_type": "set",
  "dict_type": "record",
  "model_type": "object",
  "model_attributes_type": "object",
  "dataclass_type": "object",
  "none_required": "null",
}


def received_type(value: Any) -> str:
  """What Zod's invalid_type message says it received ("string", "number", "NaN", "array", "null", ...)."""
  return _received(value)


def _received(value: Any) -> str:
  if value is None:
    return "null"
  if value is UNDEFINED:
    return "undefined"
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


def _resolve(tp: Any, raw_loc: Sequence[str | int]) -> tuple[list[str | int], Any, list[Any], bool]:
  """Walk pydantic's error location through `tp`: Zod's path (pydantic's validator tags and the member tag of a
  union of objects dropped), the annotation and metadata there (None where the walk lost the type), and whether
  the error is about a record's key (pydantic's '[key]')."""
  path: list[str | int] = []
  meta: list[Any] = []
  key_error = False
  for part in raw_loc:
    if isinstance(part, str) and _is_tag(part):
      continue
    if part == "[key]":
      key_error = True
      continue
    if tp is None:
      path.append(part)
      continue
    tp, more = _strip_annotated(tp)
    tp = _non_none(tp)
    tp, _ = _strip_annotated(tp)
    members = _union_members(tp)
    if members and all(_is_model(_base(m)) for m in members) and isinstance(part, str):
      # A union of objects: pydantic names the member it validated against (the tag, or the class name).
      member = next((m for m in members if part in _member_tags(_base(m))), None)
      if member is not None:
        tp, meta = member, []
        continue
    path.append(part)
    if _is_model(tp) and isinstance(part, str):
      found = tp.model_fields.get(part) or next((f for f in tp.model_fields.values() if f.alias == part), None)
      tp, meta = (found.annotation, list(found.metadata)) if found is not None else (None, [])
      continue
    origin = get_origin(tp)
    if origin in (list, tuple, set, frozenset, Sequence) and isinstance(part, int):
      args = get_args(tp)
      tp, meta = (args[0] if args else Any), []
      continue
    if origin is dict:
      args = get_args(tp)
      tp, meta = (args[1] if len(args) == 2 else Any), []
      continue
    tp, meta = None, []
  if tp is None:
    return path, None, [], key_error
  tp, more = _strip_annotated(tp)
  members = _union_members(tp)
  if len(members) == 1:  # `X | None`: X's own metadata (a check, a OneOf, a union branch) is the field's
    tp, inner = _strip_annotated(members[0])
    more = [*more, *inner]
  return path, tp, [*meta, *more], key_error


def _discriminator_tags(tp: Any, discriminator: str) -> list[Any]:
  """The options of a discriminated union, in declaration order (Zod's message lists them)."""
  tags: list[Any] = []
  for member in _union_members(_base(tp)) if tp is not None else []:
    model = _base(member)
    info = model.model_fields.get(discriminator) if _is_model(model) else None
    if info is not None:
      tags += _literal_values(info.annotation) or []
  return tags


def _member_tags(model: Any) -> set[Any]:
  """The tags pydantic may put in a location for a union member: its Literal field values and its class name."""
  tags: set[Any] = {model.__name__}
  for info in model.model_fields.values():
    tags.update(_literal_values(info.annotation) or [])
  return tags


def _expected_name(tp: Any) -> str:
  tp = _non_none(_strip_annotated(tp)[0])
  tp = _strip_annotated(tp)[0]
  if tp is str:
    return "string"
  members = _union_members(tp)
  if members and all(_is_model(_base(m)) or get_origin(_base(m)) is dict for m in members):
    return "object"
  if tp is bool:
    return "boolean"
  if tp is int:
    return "number"  # z.number().int(): the type is number, .int() is a check
  if tp is float:
    return "number"
  if get_origin(tp) is Literal:
    return "literal"
  if get_origin(tp) in (list, tuple):
    return "array"
  if get_origin(tp) is dict or tp is dict:
    return "record"
  if isinstance(tp, type) and issubclass(tp, BaseModel):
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
  errors = error.errors(include_url=False)
  failed_keys = [tuple(err["loc"][: list(err["loc"]).index("[key]")]) for err in errors if "[key]" in err["loc"]]
  for err in errors:
    kind = err["type"]
    if "[key]" not in err["loc"] and any(tuple(err["loc"][: len(k)]) == k for k in failed_keys):
      continue
    ctx = err.get("ctx") or {}
    raw_loc = list(err["loc"])
    if schema is not None:
      loc, tp, meta, key_error = _resolve(schema, raw_loc)
    else:
      loc, tp, meta, key_error = [p for p in raw_loc if isinstance(p, int) or not (_is_tag(p) or p == "[key]")], None, [], "[key]" in raw_loc
    if key_error:
      # z.record: a key failing its schema is one invalid_key issue at the key, whatever the key schema said.
      issue = ZodIssue("invalid_key", loc, "Invalid key in record")
      if not out or out[-1] != issue:
        out.append(issue)
      continue
    type_message = next((m.message for m in meta if isinstance(m, TypeMessage)), None)
    one_of = next((m for m in meta if isinstance(m, OneOf)), None)
    if one_of is not None and (kind == "missing" or kind in _TYPE_NAMES or kind in ("literal_error", "enum")):
      # A union/enum/literal's own `error` covers a missing key and a wrong type too.
      out.append(ZodIssue(one_of.code, loc, one_of.message, {"values": list(one_of.options)} if one_of.code == "invalid_value" else {}))
      continue
    if (kind == "missing" or kind in _TYPE_NAMES) and any(_is_union_branch(m) for m in meta):
      out.append(ZodIssue("invalid_union", loc, "Invalid input"))
      continue
    if kind in ("union_tag_invalid", "union_tag_not_found"):
      # z.discriminatedUnion with no matching option: reported at the discriminator key.
      discriminator = str(ctx.get("discriminator", "")).strip("'\"")
      tags = [f"'{tag}'" for tag in _discriminator_tags(tp, discriminator)]
      out.append(ZodIssue("invalid_union", [*loc, discriminator], type_message or "Invalid discriminator value. Expected " + " | ".join(tags)))
      continue
    if kind in _ZOD_CODES:
      out.append(ZodIssue(kind, [*loc, *ctx.get("zod_path", [])], err["msg"], dict(ctx.get("zod_params") or {})))
      continue
    if kind == "missing" and any(isinstance(m, BeforeValidator) and m.func is _coerce_number for m in meta):
      # z.coerce.number() of a missing key is Number(undefined): NaN.
      out.append(ZodIssue("invalid_type", loc, "Invalid input: expected number, received NaN", {"expected": "number"}))
      continue
    if kind == "missing":
      expected = _expected_name(tp) if tp is not None else "unknown"
      if expected == "literal":
        values = _literal_values(tp) or []
        out.append(ZodIssue("invalid_value", loc, type_message or _options_message(values), {"values": values}))
      else:
        out.append(ZodIssue("invalid_type", loc, type_message or f"Invalid input: expected {expected}, received undefined", {"expected": expected}))
      continue
    if kind == "int_type" and isinstance(err.get("input"), float):
      # A fraction for z.number().int(): the number passed its type, .int() failed (and aborted).
      out.append(ZodIssue("invalid_type", loc, type_message or "Invalid input: expected int, received number", {"expected": "int"}))
      continue
    if kind in _TYPE_NAMES or kind in ("int_from_float", "int_parsing", "float_parsing", "bool_parsing", "string_sub_type"):
      expected = _TYPE_NAMES.get(kind, "int" if kind == "int_from_float" else "number" if kind.startswith(("int", "float")) else "boolean")
      if expected in ("object", "record") and tp is not None and _expected_name(tp) != "unknown":
        expected = _expected_name(tp)
      out.append(
        ZodIssue("invalid_type", loc, type_message or f"Invalid input: expected {expected}, received {_received(err.get('input'))}", {"expected": expected})
      )
      continue
    if kind in ("literal_error", "enum"):
      values = (_literal_values(tp) if tp is not None else None) or []
      out.append(ZodIssue("invalid_value", loc, type_message or _options_message(values), {"values": values}))
      continue
    # The issue's kind comes from the pydantic error type, never from the raw input: a coerced number arrives as
    # the query string it was coerced from.
    if kind in ("string_too_short", "too_short"):
      sample = "" if kind.startswith("string") else _collection(err.get("input"))
      minimum = ctx.get("min_length", 0)
      out.append(ZodIssue("too_small", loc, _too_small(minimum, True, sample), {"minimum": minimum, "inclusive": True, "origin": _kind(sample)}))
      continue
    if kind in ("string_too_long", "too_long"):
      sample = "" if kind.startswith("string") else _collection(err.get("input"))
      maximum = ctx.get("max_length", 0)
      out.append(ZodIssue("too_big", loc, _too_big(maximum, True, sample), {"maximum": maximum, "inclusive": True, "origin": _kind(sample)}))
      continue
    if kind in ("greater_than", "greater_than_equal"):
      minimum = ctx.get("gt", ctx.get("ge", 0))
      out.append(
        ZodIssue(
          "too_small", loc, _too_small(minimum, kind.endswith("equal"), 0), {"minimum": minimum, "inclusive": kind.endswith("equal"), "origin": "number"}
        )
      )
      continue
    if kind in ("less_than", "less_than_equal"):
      maximum = ctx.get("lt", ctx.get("le", 0))
      out.append(
        ZodIssue("too_big", loc, _too_big(maximum, kind.endswith("equal"), 0), {"maximum": maximum, "inclusive": kind.endswith("equal"), "origin": "number"})
      )
      continue
    if kind == "string_pattern_mismatch":
      out.append(ZodIssue("invalid_format", loc, f"Invalid string: must match pattern /{ctx.get('pattern', '')}/", {"format": "regex"}))
      continue
    if kind == "multiple_of":
      out.append(ZodIssue("not_multiple_of", loc, f"Invalid number: must be a multiple of {ctx.get('multiple_of')}"))
      continue
    if kind == "extra_forbidden":
      # Pydantic reports each key on its own; Zod reports an object's unknown keys as one issue.
      same = out and out[-1].code == "unrecognized_keys" and list(out[-1].path) == loc[:-1]
      keys = [*(out.pop().params["keys"] if same else []), loc[-1]]
      message = ("Unrecognized keys: " if len(keys) > 1 else "Unrecognized key: ") + ", ".join(_json(key) for key in keys)
      out.append(ZodIssue("unrecognized_keys", loc[:-1], message, {"keys": keys}))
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
  if all(isinstance(v, str) for v in values):
    # z.enum([...]) keeps its options as an object's keys: integer-like ones come first, ascending.
    from api.common.js_json import js_key_order

    values = js_key_order(dict.fromkeys(values))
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
  skipped: list[tuple[str, str]] = []
  token = _SKIPPED.set(skipped)
  try:
    if _is_model(schema):
      return schema.model_validate(raw)
    depth = _DEPTH.set(_DEPTH.get() + 1)
    try:
      value = _adapter(schema).validate_python(raw)
    except ValidationError as e:
      # A ZodModel continues its own fields' checks; a bare schema's chain is continued here.
      _raise("parse", _continue_checks(schema, e.errors(include_url=False), raw))
    finally:
      _DEPTH.reset(depth)
    return _to_money(schema, value) if _DEPTH.get() == 0 else value
  except ValidationError as e:
    raise ZodValidationError(issues_of(e, schema), skipped) from e
  finally:
    _SKIPPED.reset(token)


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
  "Undefined",
  "RefineCtx",
  "transform",
  "SafeParseResult",
  "TypeMessage",
  "ZBool",
  "ZCoerceInt",
  "ZCoerceNumber",
  "ZInt",
  "MONEY",
  "ZMoney",
  "ZNumber",
  "ZTrue",
  "is_money",
  "ZString",
  "ZodIssue",
  "ZodModel",
  "ZodValidationError",
  "email",
  "gt",
  "gte",
  "guid",
  "int_check",
  "iso_datetime",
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
  "run_checks",
  "safe_parse",
  "trim",
  "js_trim",
  "url",
  "uuid",
  "zod_issue",
  "zod_output",
]
