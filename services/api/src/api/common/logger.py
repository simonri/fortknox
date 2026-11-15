"""Structured logger for server-side code (port of lib/logger.ts).

`create_logger(module, base)` gives `info`/`warn`/`error`/`child` with the TS calling convention: any args after
the message are merged into the structured record:
  - an exception becomes `err: {name, message, stack, code?}` (the first one; later ones land in `details`),
  - a plain dict merges into the context fields (after PII redaction),
  - anything else goes into `details: [...]`.
`log.child({...})` binds context merged into every later call.

Records are written through the app's structlog pipeline (api.logging): JSON in production, pretty text in
development. In testing only `error` records reach the console (Accounted's NODE_ENV=test contract).

Observability: every `error` record, plus any record flagged `alert: True` at any level, is also handed to the
observability sink (api.common.observability), and it is handed over even when console output is suppressed. The
record is redacted with api.common.observability.redact before either path sees it; the sink redacts again.
Production stdout drops error stacks (the sink keeps them to group on).

The same guarantees cover code that logs through structlog directly (`structlog.get_logger(...).error(...)`):
`observability_processor` sits in the structlog chain, redacts the event and its fields, and forwards error-level
and alert-flagged events to the sink, which is what Accounted got by having every call site use createLogger.
"""

import sys
from collections.abc import MutableMapping
from datetime import UTC, datetime
from typing import Any, Literal

import structlog

from api.common.js_error import UNDEFINED
from api.common.observability.redact import REDACT_KEYS, REDACTED, redact, redact_string
from api.common.observability.sink import ObservabilityLevel, capture_exception, capture_message
from api.settings import Environment, settings

type LogLevel = Literal["info", "warn", "error"]
type LogContext = dict[str, Any]
type LogRecord = dict[str, Any]

# The sink speaks the vendor-neutral vocabulary ('warning', not 'warn'): an alert-flagged warn must not page as error.
SINK_LEVEL: dict[LogLevel, ObservabilityLevel] = {"info": "info", "warn": "warning", "error": "error"}

_STDLIB_LEVEL = {"info": 20, "warn": 30, "error": 40}
# Keys structlog itself owns in an event dict; a record field of the same name is renamed on the way out.
_STRUCTLOG_KEYS = frozenset({"event", "level", "logger", "timestamp", "exc_info", "stack_info"})
_EMITTED = "_fortknox_record"


def _is_plain_object(value: Any) -> bool:
  """`Object.getPrototypeOf(v) === Object.prototype`: a dict exactly, not a subclass or another mapping."""
  return type(value) is dict


def _should_log(level: LogLevel) -> bool:
  if settings.ENV == Environment.testing:
    return level == "error"
  return True


def _now_iso() -> str:
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def build_record(level: LogLevel, module: str, base: LogContext, message: str, args: tuple[Any, ...]) -> LogRecord:
  ctx: dict[str, Any] = dict(base)
  err: Any = UNDEFINED
  details: list[Any] = []
  for arg in args:
    if isinstance(arg, BaseException):
      # First exception wins; later ones land in details.
      if err is UNDEFINED:
        err = redact(arg)
      else:
        details.append(redact(arg))
    elif _is_plain_object(arg):
      ctx.update(redact(arg))
    elif arg is not UNDEFINED:
      details.append(redact(arg))
  record: LogRecord = {"level": level, "module": module, "msg": redact_string(message), "ts": _now_iso(), **redact(ctx)}
  if err is not UNDEFINED:
    record["err"] = err
  if details:
    record["details"] = details
  return record


def _is_serialized_error(value: Any) -> bool:
  """A `redact()`-serialized exception: `{name, message, stack, ...}`."""
  return isinstance(value, dict) and isinstance(value.get("name"), str) and isinstance(value.get("message"), str) and "stack" in value


def strip_error_stacks(value: Any) -> Any:
  """Drop `stack` from every serialized error in the value, however nested. The STDOUT half of the stack policy:
  production log lines stay small; the sink path deliberately keeps the (redacted) stack."""
  if isinstance(value, list):
    return [strip_error_stacks(v) for v in value]
  if isinstance(value, dict):
    drop = _is_serialized_error(value)
    return {k: strip_error_stacks(v) for k, v in value.items() if not (drop and k == "stack")}
  return value


def _has_alert_flag(base: LogContext, args: tuple[Any, ...]) -> bool:
  """`alert: True` is honoured on the bound context and on any of the call's own context dicts."""
  if base.get("alert") is True:
    return True
  return any(_is_plain_object(arg) and arg.get("alert") is True for arg in args)


def _forward_to_sink(record: LogRecord) -> None:
  """Hand a finished (already redacted) record to the sink: an exception as an exception, anything else as a
  message at the record's own severity. Both entry points swallow their own failures."""
  rest = {k: v for k, v in record.items() if k not in ("level", "module", "msg", "ts", "err", "details")}
  context: dict[str, Any] = {
    **rest,
    "module": record["module"],
    "logLevel": record["level"],
    "loggedAt": record["ts"],
    "logMessage": record["msg"],
  }
  if "details" in record:
    context["details"] = record["details"]
  if "err" in record:
    capture_exception(record["err"], context)
  else:
    capture_message(record["msg"], SINK_LEVEL[record["level"]], context)


def _emit(record: LogRecord) -> None:
  out = strip_error_stacks(record) if settings.ENV == Environment.production else record
  fields = {(f"ctx_{k}" if k in _STRUCTLOG_KEYS else k): v for k, v in out.items() if k not in ("level", "module", "msg", "ts")}
  fields["ts"] = out["ts"]
  structlog.get_logger(record["module"]).log(_STDLIB_LEVEL[record["level"]], out["msg"], **fields, **{_EMITTED: True})


def _write(module: str, base: LogContext, level: LogLevel, message: str, args: tuple[Any, ...]) -> None:
  # Errors always report. `alert: True` also reports at info/warn, even when console output is suppressed, so an
  # explicit alert can never be swallowed by the console log-level policy.
  forward = level == "error" or _has_alert_flag(base, args)
  to_console = _should_log(level)
  if not forward and not to_console:
    return
  record = build_record(level, module, base, message, args)
  if forward:
    _forward_to_sink(record)
  if to_console:
    _emit(record)


class Logger:
  def __init__(self, module: str, base: LogContext) -> None:
    self.module = module
    self.base = base

  def _log(self, level: LogLevel, message: str, args: tuple[Any, ...]) -> None:
    _write(self.module, self.base, level, message, args)

  def info(self, message: str, *args: Any) -> None:
    self._log("info", message, args)

  def warn(self, message: str, *args: Any) -> None:
    self._log("warn", message, args)

  def error(self, message: str, *args: Any) -> None:
    self._log("error", message, args)

  def child(self, extra: LogContext) -> "Logger":
    return Logger(self.module, {**self.base, **extra})


def create_logger(module: str, base: LogContext | None = None) -> Logger:
  return Logger(module, dict(base or {}))


class _TestLogger(Logger):
  def __init__(self, module: str, sink: list[LogRecord], base: LogContext) -> None:
    super().__init__(module, base)
    self._sink = sink

  def _log(self, level: LogLevel, message: str, args: tuple[Any, ...]) -> None:
    self._sink.append(build_record(level, self.module, self.base, message, args))

  def child(self, extra: LogContext) -> Logger:
    return _TestLogger(self.module, self._sink, {**self.base, **extra})


def create_test_logger(module: str, sink: list[LogRecord], base: LogContext | None = None) -> Logger:
  """Test-only: a logger that appends its records to `sink` instead of writing them. A pure record builder: it does
  NOT forward to the observability sink (register a fake sink and use `create_logger` to assert on that)."""
  return _TestLogger(module, sink, dict(base or {}))


# ── structlog bridge ─────────────────────────────────────────────────────────────────────────────────────────

_EVENT_KEYS = frozenset({"event", "level", "logger", "timestamp", "exc_info", "stack_info", "_record", "_from_structlog", "positional_args"})
_ERROR_LEVELS = frozenset({"error", "exception", "critical", "fatal"})
_SINK_LEVEL_OF = {"debug": "debug", "info": "info", "warning": "warning", "warn": "warning"}


def _exception_of(exc_info: Any) -> BaseException | None:
  if isinstance(exc_info, BaseException):
    return exc_info
  if isinstance(exc_info, tuple) and len(exc_info) == 3 and isinstance(exc_info[1], BaseException):
    return exc_info[1]
  if exc_info is True:
    return sys.exc_info()[1]
  return None


def observability_processor(_logger: Any, method_name: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
  """structlog processor: what createLogger guaranteed, for code that logs through structlog directly. Redacts the
  event and every field (the key denylist, personnummer, emails, IBANs, API keys), and forwards error-level and
  `alert=True` events to the observability sink with the fields as context. Records written by `create_logger` are
  already redacted and forwarded, and pass through untouched."""
  if event_dict.pop(_EMITTED, False):
    return event_dict
  for key in list(event_dict.keys()):
    if key in _EVENT_KEYS:
      continue
    try:
      event_dict[key] = REDACTED if key.lower() in REDACT_KEYS else redact(event_dict[key], key)
    except Exception:  # e.g. a self-referencing object; never let an unredactable field through, nor raise
      event_dict[key] = REDACTED
  event = event_dict.get("event")
  if isinstance(event, str):
    event_dict["event"] = redact_string(event)
  level = str(event_dict.get("level") or method_name).lower()
  is_error = level in _ERROR_LEVELS
  if not is_error and event_dict.get("alert") is not True:
    return event_dict
  context = {k: v for k, v in event_dict.items() if k not in _EVENT_KEYS}
  context.update(
    {
      "module": event_dict.get("logger"),
      "logLevel": "error" if is_error else ("warn" if level == "warning" else level),
      "loggedAt": _now_iso(),
      "logMessage": event_dict.get("event"),
    }
  )
  error = _exception_of(event_dict.get("exc_info"))
  message = event_dict.get("event") if isinstance(event_dict.get("event"), str) else str(event_dict.get("event"))
  if error is not None:
    capture_exception(error, context)
  else:
    capture_message(message, "error" if is_error else _SINK_LEVEL_OF.get(level, "info"), context)  # type: ignore[arg-type]
  return event_dict

