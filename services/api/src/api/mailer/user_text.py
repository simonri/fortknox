"""Safe rendering of user-authored text in outgoing mail; port of src/lib/email/user-text.ts.

Company-editable email texts (company_settings.invoice_email_texts) are untrusted input: they must be escaped
before interpolation into HTML templates and kept single-line when used as mail headers.
"""

import re

from api.common.zod import js_trim

_NEWLINE = re.compile(r"\r\n|\r|\n")
_NEWLINES = re.compile(r"[\r\n]+")
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")


def escape_html(value: str) -> str:
  return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;")


def user_text_to_html(value: str) -> str:
  """Escape FIRST, then convert newlines: a '<br>' typed by the user arrives escaped; only OUR <br> survives."""
  return _NEWLINE.sub("<br>", escape_html(value))


def sanitize_subject_line(value: str) -> str:
  """Mail-header hygiene: a subject must be a single line (header injection)."""
  return js_trim(_NEWLINES.sub(" ", value))


def apply_placeholders(template: str, values: dict[str, str]) -> str:
  """Fixed-set {x} substitution.

  Single pass: substituted VALUES are never re-scanned, so a customer named '{belopp}' stays literal. Unknown keys
  are left as-is so the user sees and fixes typos. Keys are matched after trim + toLowerCase (forgiving of
  '{ Förnamn }').
  """

  def substitute(match: re.Match[str]) -> str:
    value = values.get(js_trim(match.group(1)).lower())
    return value if value is not None else match.group(0)

  return _PLACEHOLDER.sub(substitute, template)
