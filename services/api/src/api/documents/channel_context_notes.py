"""Render the verified human answers captured on a chat-sourced inbox item (invoice_inbox_items.channel_context,
written by the WhatsApp intake bot) as ONE compact Swedish line for the booking notes path (port of
src/lib/documents/channel-context-notes.ts; the web copy is apps/web/src/lib/documents/channel-context-notes.ts).

The rendered string travels through the existing `notes` parameters (book-direct, convert, bulk-book via
categorize-core) and ends up appended to the verifikat description, which caps at 500 chars. This renderer therefore
stays well under that: at most CHANNEL_CONTEXT_NOTES_MAX chars, truncating the participant list by WHOLE names
("… och 3 till"), never mid-name.

Precedence: representation answers first (Skatteverket's dokumentationskrav for representation: deltagare + syfte
belong on the verifikat), then the sender's explicit note. The photo caption is the weakest signal: nobody was asked
for it and nobody reviewed it, so it is OFF by default and only renders where a human sees the result before it is
posted (include_caption).

Deliberately Swedish-only output: the verifikat description is a regulatory surface, not UI chrome. Lengths and
slices count UTF-16 code units, as the TS string did.
"""

from typing import Any

from api.common.zod import js_trim

# Cap on the rendered line. 220 leaves the description's 500-char cap plenty of room for the bank text / supplier
# prefix it is appended to.
CHANNEL_CONTEXT_NOTES_MAX = 220


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le")) // 2


def _utf16_slice(s: str, end: int) -> str:
  return s.encode("utf-16-le")[: end * 2].decode("utf-16-le", errors="surrogatepass")


def render_channel_participant(p: dict[str, Any]) -> str:
  """ "Anna Berg (Volvo)" with a company, bare "Jakob W" without (the sender themselves usually answers without
  naming their own company)."""
  name = js_trim(p.get("name") or "")
  if not name:
    return ""
  company = js_trim(p.get("company") or "")
  return f"{name} ({company})" if company else name


def _build_line(names: list[str], dropped_count: int, purpose: str | None, user_note: str | None) -> str:
  parts: list[str] = []
  if names:
    suffix = f" … och {dropped_count} till" if dropped_count > 0 else ""
    parts.append(f"Representation: {', '.join(names)}{suffix}")
  if purpose:
    parts.append(f"Syfte: {purpose}")
  if user_note:
    parts.append(user_note)
  return " · ".join(parts)


def _cap_free_text(line: str) -> str:
  """Last-resort cap for free text (purpose/note/caption): a runaway free-text field is cut with an ellipsis. The
  result is always <= CHANNEL_CONTEXT_NOTES_MAX."""
  if _utf16_len(line) <= CHANNEL_CONTEXT_NOTES_MAX:
    return line
  return f"{_utf16_slice(line, CHANNEL_CONTEXT_NOTES_MAX - 1).rstrip(_JS_WS)}…"


_JS_WS = " \t\n\v\f\r                 　﻿"


def _trimmed_or_none(value: Any) -> str | None:
  if not isinstance(value, str):
    return None
  return js_trim(value) or None


def render_channel_context_notes(ctx: dict[str, Any] | None, *, include_caption: bool = False) -> str | None:
  """`include_caption`: render the raw photo caption when there is neither a representation answer nor a sender note.
  Off by default on purpose: every unattended path writes straight into a posted verifikat, which BFL 5 kap 5 § only
  lets you change through a formal rättelse. Pass True only where a human sees the string and can edit it before
  booking (the Bokför direkt dialog prefill)."""
  if not ctx:
    return None

  representation = ctx.get("representation") or {}
  names = [n for n in (render_channel_participant(p) for p in (representation.get("participants") or [])) if n]
  purpose = _trimmed_or_none(representation.get("purpose"))
  user_note = _trimmed_or_none(ctx.get("user_note"))
  caption = _trimmed_or_none(ctx.get("caption")) if include_caption else None

  # Caption (when allowed) only if there is neither a representation answer nor a note.
  if not names and not purpose and not user_note:
    return _cap_free_text(caption) if caption else None

  # Full participant list first; drop whole names from the end until the line fits. Keeps at least one name so the
  # representation trail never degrades to a bare count.
  keep = len(names)
  while True:
    line = _build_line(names[:keep], len(names) - keep, purpose, user_note)
    if _utf16_len(line) <= CHANNEL_CONTEXT_NOTES_MAX:
      return line
    if keep > 1:
      keep -= 1
      continue
    return _cap_free_text(line)
