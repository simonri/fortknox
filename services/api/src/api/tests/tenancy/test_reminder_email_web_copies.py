"""Drift guard for apps/web/src/lib/email/reminder-templates.ts, the settings UI's copy of the mailer's values.

In Accounted ReminderEmailTextsSettings imported REMINDER_EMAIL_DEFAULT_TEXTS and REMINDER_EMAIL_PLACEHOLDER_KEYS from
the same module the reminder mail was rendered from, so the editor's prefill was exactly what went out. The templates
now live in api.mailer.reminder_templates and the settings UI in apps/web, so the web file spells the values out. This
reads them from its source (each value is one or more double-quoted literals joined by `+`) and compares them with the
mailer's.
"""

import json
import re
from pathlib import Path

from api.mailer.reminder_templates import REMINDER_EMAIL_DEFAULT_TEXTS, REMINDER_EMAIL_PLACEHOLDER_KEYS

WEB_COPY = Path(__file__).resolve().parents[6] / "apps" / "web" / "src" / "lib" / "email" / "reminder-templates.ts"

_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _source() -> str:
  return WEB_COPY.read_text(encoding="utf-8")


def _join_literals(expression: str) -> str:
  return "".join(json.loads(f'"{part}"') for part in _STRING.findall(expression))


def _web_placeholder_keys() -> list[str]:
  match = re.search(r"export const REMINDER_EMAIL_PLACEHOLDER_KEYS = \[(.*?)\] as const;", _source(), re.DOTALL)
  assert match is not None, "REMINDER_EMAIL_PLACEHOLDER_KEYS is not declared as a string array literal"
  return [json.loads(f'"{key}"') for key in _STRING.findall(match.group(1))]


def _web_default_texts() -> dict[str, dict[str, str]]:
  match = re.search(r"export const REMINDER_EMAIL_DEFAULT_TEXTS: Record<.*?> = \{(.*?)\n\};", _source(), re.DOTALL)
  assert match is not None, "REMINDER_EMAIL_DEFAULT_TEXTS is not declared as an object literal"
  texts: dict[str, dict[str, str]] = {}
  for level, block in re.findall(r"^  (\w+): \{(.*?)^  \},", match.group(1), re.DOTALL | re.MULTILINE):
    fields = re.findall(r"^    (\w+):(.*?)(?=^    \w+:|\Z)", block, re.DOTALL | re.MULTILINE)
    texts[level] = {name: _join_literals(expression) for name, expression in fields}
  return texts


def test_the_web_placeholder_keys_are_the_mailers() -> None:
  assert _web_placeholder_keys() == list(REMINDER_EMAIL_PLACEHOLDER_KEYS)


def test_the_web_default_texts_are_the_mailers() -> None:
  assert _web_default_texts() == REMINDER_EMAIL_DEFAULT_TEXTS
