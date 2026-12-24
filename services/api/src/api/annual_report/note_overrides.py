"""User-edited note texts for the K3 årsredovisning (src/lib/bokslut/arsredovisning/note-overrides.ts).

The generated text stays the default; an override replaces only the body of one note, keyed by a stable note key (never the
note number, which shifts with the notes present). Only text notes are editable: a note whose body is computed from the
books (anläggningstillgångar, medelantal, uppskjutna skatter, aktiekapital) must keep tying to the statements, and the
ställda säkerheter / eventualförpliktelser / koncern notes already have their own fields."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.annual_report.types import NoteEntry
from api.common.zod import js_trim

type EditableNoteKey = Literal["redovisningsprinciper", "vasentliga_handelser_efter_balansdagen"]
type NoteOverrides = dict[EditableNoteKey, str]

_TITLES: dict[EditableNoteKey, str] = {
  "redovisningsprinciper": "Redovisnings- och värderingsprinciper",
  "vasentliga_handelser_efter_balansdagen": "Väsentliga händelser efter balansdagen",
}
EDITABLE_NOTE_KEYS = tuple(_TITLES)

# Max length of one override (API cap; the DB CHECK bounds the whole object).
NOTE_OVERRIDE_MAX_LENGTH = 8000


def editable_note_key_for_title(title: str) -> EditableNoteKey | None:
  return next((key for key, known in _TITLES.items() if known == title), None)


def normalize_note_overrides(value: Any) -> NoteOverrides:
  """Only known keys with non-blank text. Blank means "use the generated text", so it is dropped rather than stored."""
  if not isinstance(value, Mapping):
    return {}
  return {key: text for key, text in value.items() if key in _TITLES and isinstance(text, str) and js_trim(text)}


def apply_note_overrides(notes: Sequence[NoteEntry], overrides: Mapping[EditableNoteKey, str]) -> list[NoteEntry]:
  """Tag the editable notes with their key and swap in the user's text. The generated body travels along on overridden notes
  so the studio can offer "reset to generated text" without another round trip."""
  result: list[NoteEntry] = []
  for note in notes:
    key = editable_note_key_for_title(note["title"])
    if key is None:
      result.append(note)
    elif key in overrides:
      result.append({**note, "key": key, "body": overrides[key], "generated_body": note["body"]})
    else:
      result.append({**note, "key": key})
  return result
