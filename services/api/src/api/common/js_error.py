"""How the lib/errors port reads a thrown value the way the TS read `unknown` (platform.api.04).

The TS error mappers take anything: a string, a plain object (a route body, a supabase-js `{code, message}`), an
`Error` with own props (`Object.assign(new Error(msg), {code})`) or a typed error class. In Python those are a `str`,
a `Mapping`, a `BaseException` with attributes, and any other object. These helpers give them JS semantics:

- `prop(v, key)` is `v[key]` / `v.key`: a mapping's item, an exception's `message`/`name` or own attribute, or any
  other object's attribute. Missing is `UNDEFINED` (JS `undefined`), kept apart from None (`null`).
- `own_props(e)` is `{...e}` of an Error: its own attributes, without the (non-enumerable) message.
- `error_message(e)` / `error_name(e)` are `e.message` / `e.name`.
- `js_record_get(record, key)` is `record[key]` on a TS plain-object record (`Record<string, T>`): an own entry, else
  the String() of the Object.prototype member a JS lookup answers for that key, else None (undefined).
- A database error from the driver (SQLAlchemy `DBAPIError`, asyncpg `PostgresError`) reads as supabase-js returned
  it: `{code: <SQLSTATE>, message, details, hint}` (`database_error_fields`), so the SQLSTATE dispatch of the TS
  applies to it.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.common.zod import UNDEFINED, Undefined, js_trim

# What `record[key]` answers on a plain object without that own key, for each own property of Object.prototype, as
# String() reads it (the mappers interpolate it, or the caller passes it to encodeURIComponent). Pinned against Node
# by tests/parity/platform (errors_proto_record_get.expected.json.gz, which also records the key list).
_OBJECT_PROTOTYPE_STRINGS: dict[str, str] = {
  "constructor": "function Object() { [native code] }",
  **{
    name: f"function {name}() {{ [native code] }}"
    for name in (
      "__defineGetter__",
      "__defineSetter__",
      "hasOwnProperty",
      "__lookupGetter__",
      "__lookupSetter__",
      "isPrototypeOf",
      "propertyIsEnumerable",
      "toString",
      "valueOf",
      "toLocaleString",
    )
  },
  "__proto__": "[object Object]",
}

__all__ = [
  "UNDEFINED",
  "Undefined",
  "as_js",
  "database_error_fields",
  "error_message",
  "error_name",
  "error_with",
  "is_array",
  "is_error",
  "is_number",
  "is_object",
  "is_object_prototype_key",
  "is_string",
  "js_record_get",
  "js_str",
  "js_trim",
  "own_props",
  "prop",
  "truthy",
]


def is_error(value: Any) -> bool:
  """`value instanceof Error`."""
  return isinstance(value, BaseException)


def is_string(value: Any) -> bool:
  return isinstance(value, str)


def is_number(value: Any) -> bool:
  """`typeof value === 'number'` (a Decimal from the Python engine counts; a bool does not)."""
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def is_array(value: Any) -> bool:
  return isinstance(value, list | tuple)


def is_object(value: Any) -> bool:
  """`typeof value === 'object' && value !== null` (arrays included, as in JS)."""
  return value is not None and value is not UNDEFINED and not isinstance(value, str | bool | int | float | Decimal)


def truthy(value: Any) -> bool:
  """JS truthiness for the values these mappers see (0, NaN, '' and null/undefined are falsy)."""
  if value is None or value is UNDEFINED:
    return False
  if isinstance(value, float) and value != value:
    return False
  if isinstance(value, str | int | float | Decimal):
    return bool(value)
  return True


def error_message(error: BaseException) -> str:
  """`error.message`."""
  own = vars(error).get("message") if hasattr(error, "__dict__") else None
  if isinstance(own, str):
    return own
  if error.args and isinstance(error.args[0], str):
    return error.args[0]
  return str(error) if error.args else ""


def error_name(error: BaseException) -> str:
  """`error.name`: an own `name`, else the class's `js_name` (a class standing in for a plain JS Error sets it to
  'Error'), else the class name, with a plain Exception reading as JS's 'Error'."""
  own = vars(error).get("name") if hasattr(error, "__dict__") else None
  if isinstance(own, str):
    return own
  declared = getattr(type(error), "js_name", None)
  if isinstance(declared, str):
    return declared
  name = type(error).__name__
  return "Error" if name == "Exception" else name


def own_props(error: BaseException) -> dict[str, Any]:
  """`{...error}`: the error's own enumerable properties (never `message`, which JS keeps non-enumerable)."""
  if not hasattr(error, "__dict__"):
    return {}
  return {k: v for k, v in vars(error).items() if not k.startswith("_") and k != "message"}


def error_with(message: str, **props: Any) -> Exception:
  """`Object.assign(new Error(message), props)`."""
  error = Exception(message)
  for key, value in props.items():
    setattr(error, key, value)
  return error


def database_error_fields(error: Any) -> dict[str, Any] | None:
  """The supabase-js `{code, message, details, hint}` of a driver error, or None when `error` is not one.

  SQLAlchemy wraps the driver's exception (`DBAPIError.orig`); asyncpg's own `PostgresError` carries `sqlstate`,
  the server's message (`args[0]`, without SQLAlchemy's `[SQL: ...]` suffix), `detail` and `hint`."""
  if not isinstance(error, BaseException):
    return None
  chain: list[BaseException] = [error]
  orig = getattr(error, "orig", None)
  if isinstance(orig, BaseException):
    chain.append(orig)
  if chain[-1].__cause__ is not None:
    chain.append(chain[-1].__cause__)
  # The driver's own exception first: SQLAlchemy's asyncpg adapter prefixes its message with the class name.
  chain.sort(key=lambda e: 0 if type(e).__module__.startswith("asyncpg") else 1)
  for candidate in chain:
    code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
    if isinstance(code, str) and code:
      message = getattr(candidate, "message", None)
      if not isinstance(message, str):
        message = candidate.args[0] if getattr(candidate, "args", None) and isinstance(candidate.args[0], str) else str(candidate)
      return {
        "code": code,
        "message": message,
        "details": getattr(candidate, "detail", None),
        "hint": getattr(candidate, "hint", None),
      }
  return None


def as_js(value: Any) -> Any:
  """A driver error as the plain `{code, message, details, hint}` object supabase-js returned; anything else as is."""
  if isinstance(value, BaseException):
    fields = database_error_fields(value)
    if fields is not None:
      return fields
  return value


def prop(value: Any, key: str) -> Any:
  """`value[key]`, or UNDEFINED. On null/undefined it is UNDEFINED rather than a TypeError (optional chaining)."""
  if value is None or value is UNDEFINED:
    return UNDEFINED
  if isinstance(value, Mapping):
    return value.get(key, UNDEFINED)
  if isinstance(value, BaseException):
    if key == "message":
      return error_message(value)
    if key == "name":
      return error_name(value)
    if hasattr(value, "__dict__") and key in vars(value):
      return vars(value)[key]
    return getattr(value, key, UNDEFINED) if not key.startswith("_") and key not in ("args",) else UNDEFINED
  if isinstance(value, str | int | float | bool | Decimal | list | tuple):
    return UNDEFINED
  return getattr(value, key, UNDEFINED)


def js_str(value: Any) -> str:
  """`String(value)` for the JSON-like values these mappers interpolate."""
  from api.common.js_json import js_number

  if value is None:
    return "null"
  if value is UNDEFINED:
    return "undefined"
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int | float):
    return js_number(value)
  if isinstance(value, Decimal):
    return js_number(float(value))
  if isinstance(value, str):
    return value
  if isinstance(value, list | tuple):
    return js_join(value, ",")
  if isinstance(value, BaseException):
    message = error_message(value)
    name = error_name(value)
    return f"{name}: {message}" if message else name
  return "[object Object]"


def js_join(values: list[Any] | tuple[Any, ...], separator: str) -> str:
  """`Array.prototype.join(separator)`: null and undefined elements join as the empty string."""
  return separator.join("" if v is None or v is UNDEFINED else js_str(v) for v in values)


def js_slice(value: str, end: int) -> str:
  """`String.prototype.slice(0, end)`: counts UTF-16 code units, so a cut inside a surrogate pair keeps its high half."""
  return value.encode("utf-16-le", "surrogatepass")[: end * 2].decode("utf-16-le", "surrogatepass")


def js_record_get[V](record: Mapping[str, V], key: str) -> V | str | None:
  """`record[key]` on a TS plain-object record: the own entry, else what Object.prototype answers for the key (as its
  String()), else None (undefined). PLAN §1 decision 1 keeps that prototype-key quirk where a mapper interpolates the
  value; where a mapper reads a field off the member instead, it checks `is_object_prototype_key` and reproduces the
  undefined the TS reads (DECISIONS 2026-11-15, platform.api.04 prototype keys)."""
  if key in record:
    return record[key]
  return _OBJECT_PROTOTYPE_STRINGS.get(key)


def is_object_prototype_key(key: Any) -> bool:
  """Whether `record[key]` on a TS plain-object record without that own key answers an Object.prototype member (always
  truthy: a function, or Object.prototype itself for '__proto__'). Any field read off that member is undefined."""
  return isinstance(key, str) and key in _OBJECT_PROTOTYPE_STRINGS
