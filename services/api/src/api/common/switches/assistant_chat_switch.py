"""ASSISTANT_CHAT_ENABLED: the built-in assistant (the floating button, the Chatt row, the /chat pages, the panel a page
opens, and the turns behind POST /api/agent/invoke and POST /api/agent/ask). Port of
src/lib/env/assistant-chat-switch.ts.

On until someone switches it off: unset, empty or any other value keeps the chat; `false`, `0`, `off` or `no` (any
case, trimmed) switches it off. Off is per company: the companies in ASSISTANT_CHAT_COMPANY_IDS keep the chat through
ASSISTANT_CHAT_UNTIL. The switch never stops the MCP server, agent profiles and memory, pending operations or
categorisation; nothing is deleted.
"""

from api.common.invariants.iso_date import is_sane_date_string
from api.common.switches._env import Env, process_env
from api.common.zod import js_trim

_OFF_VALUES = frozenset({"false", "0", "off", "no"})


def assistant_chat_enabled(env: Env | None = None) -> bool:
  """Whether the built-in assistant is switched on in this installation."""
  raw = process_env(env).get("ASSISTANT_CHAT_ENABLED")
  return raw is None or js_trim(raw).lower() not in _OFF_VALUES


def assistant_chat_until(env: Env | None = None) -> str | None:
  """ASSISTANT_CHAT_UNTIL: the last day the companies that keep the chat have it, as YYYY-MM-DD. None when unset or
  not a date: they keep it until the list is emptied."""
  raw = process_env(env).get("ASSISTANT_CHAT_UNTIL")
  value = js_trim(raw) if raw is not None else ""
  return value if is_sane_date_string(value) else None


def _kept_companies(env: Env | None) -> set[str]:
  raw = process_env(env).get("ASSISTANT_CHAT_COMPANY_IDS") or ""
  return {part for part in (js_trim(s) for s in raw.lower().split(",")) if part}


def assistant_chat_off_for_everyone(today: str, env: Env | None = None) -> bool:
  """Whether the built-in assistant is gone for every company: switched off with nobody on the list of companies that
  keep it, or past the last day. A route that would run a turn asks this first: the answer needs no company."""
  if assistant_chat_enabled(env):
    return False
  until = assistant_chat_until(env)
  if until is not None and today > until:
    return True
  return len(_kept_companies(env)) == 0


def assistant_chat_row_shown(today: str, env: Env | None = None) -> bool:
  """Whether the Chatt row is in the menu: for every company while some company has the chat."""
  return not assistant_chat_off_for_everyone(today, env)


def assistant_chat_enabled_for(company_id: str | None, today: str, env: Env | None = None) -> bool:
  """Whether this company has the built-in assistant. Switched on, every company has it; switched off, only the
  companies in ASSISTANT_CHAT_COMPANY_IDS, through ASSISTANT_CHAT_UNTIL. `today` is the Swedish calendar day
  (today_iso_stockholm)."""
  if assistant_chat_enabled(env):
    return True
  if not company_id:
    return False
  until = assistant_chat_until(env)
  if until is not None and today > until:
    return False
  return company_id.lower() in _kept_companies(env)


__all__ = [
  "assistant_chat_enabled",
  "assistant_chat_enabled_for",
  "assistant_chat_off_for_everyone",
  "assistant_chat_row_shown",
  "assistant_chat_until",
]
