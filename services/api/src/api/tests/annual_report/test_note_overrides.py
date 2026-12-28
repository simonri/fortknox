"""src/lib/bokslut/arsredovisning/__tests__/note-overrides.test.ts: the user's own text for a generated note."""

from typing import Any

import pytest
from api.annual_report.note_overrides import apply_note_overrides, editable_note_key_for_title, normalize_note_overrides
from api.annual_report.types import NoteEntry

NOTES: list[NoteEntry] = [
  {"number": 1, "title": "Redovisnings- och värderingsprinciper", "body": "Genererad princip."},
  {"number": 2, "title": "Medelantal anställda", "body": "Två."},
  {"number": 3, "title": "Väsentliga händelser efter balansdagen", "body": "Inga."},
]


class TestNormalizeNoteOverrides:
  def test_keeps_known_keys_with_text_and_drops_blanks_unknown_keys_and_non_strings(self) -> None:
    stored = {"redovisningsprinciper": "Egen.", "vasentliga_handelser_efter_balansdagen": "  ", "medelantal_anstallda": "Tio.", "other": 3}
    assert normalize_note_overrides(stored) == {"redovisningsprinciper": "Egen."}

  @pytest.mark.parametrize("stored", [None, "x", ["x"]])
  def test_returns_an_empty_object_for_anything_that_is_not_an_object(self, stored: Any) -> None:
    assert normalize_note_overrides(stored) == {}


class TestApplyNoteOverrides:
  def test_replaces_the_body_of_an_overridden_note_and_keeps_the_generated_text(self) -> None:
    assert apply_note_overrides(NOTES, {"redovisningsprinciper": "Egen."})[0] == {
      "number": 1,
      "title": "Redovisnings- och värderingsprinciper",
      "body": "Egen.",
      "key": "redovisningsprinciper",
      "generated_body": "Genererad princip.",
    }

  def test_tags_editable_notes_without_an_override_and_leaves_computed_notes_alone(self) -> None:
    result = apply_note_overrides(NOTES, {})
    assert result[1] == NOTES[1]
    assert result[2] == {**NOTES[2], "key": "vasentliga_handelser_efter_balansdagen"}

  def test_maps_titles_to_keys(self) -> None:
    assert editable_note_key_for_title("Medelantal anställda") is None
    assert editable_note_key_for_title("Redovisnings- och värderingsprinciper") == "redovisningsprinciper"
