"""Port of src/lib/documents/__tests__/channel-context-notes.test.ts (13 cases). The same TS file also runs verbatim
against the web copy (apps/web/src/lib/documents/channel-context-notes.test.ts).

renderChannelContextNotes: the one string WhatsApp chat context becomes on its way into a verifikat description. Pins
precedence (representation > user_note > caption), the caption opt-in, the 220-char cap, and whole-name participant
truncation ("… och N till", never a name cut mid-way).
"""

import re
from typing import Any

from api.documents.channel_context_notes import CHANNEL_CONTEXT_NOTES_MAX, render_channel_context_notes, render_channel_participant


def _len(s: str) -> int:
  return len(s.encode("utf-16-le")) // 2


def rep_ctx(participants: list[dict[str, Any]], purpose: str | None = None, **extra: Any) -> dict[str, Any]:
  return {
    "channel": "whatsapp",
    "representation": {"participants": participants, "purpose": purpose, "event_date": None, "raw_answer": "raw", "answered_at": "2026-08-01T12:00:00Z"},
    **extra,
  }


class TestRenderChannelContextNotes:
  def test_renders_a_full_representation_answer_participants_with_company_then_purpose(self) -> None:
    ctx = rep_ctx([{"name": "Anna Berg", "company": "Volvo"}, {"name": "Jakob W", "company": None}], "uppföljning av avtal")
    assert render_channel_context_notes(ctx) == "Representation: Anna Berg (Volvo), Jakob W · Syfte: uppföljning av avtal"

  def test_renders_a_self_participant_no_company_as_the_bare_name(self) -> None:
    assert render_channel_participant({"name": " Jakob W ", "company": None}) == "Jakob W"
    assert render_channel_participant({"name": "Anna", "company": "  "}) == "Anna"
    ctx = rep_ctx([{"name": "Jakob W", "company": None}], "lunch med kund")
    assert render_channel_context_notes(ctx) == "Representation: Jakob W · Syfte: lunch med kund"

  def test_renders_purpose_alone_when_the_participant_list_is_empty(self) -> None:
    assert render_channel_context_notes(rep_ctx([], "kundmiddag")) == "Syfte: kundmiddag"

  def test_truncates_the_participant_list_by_whole_names_with_och_n_till(self) -> None:
    participants = [{"name": f"Deltagare Efternamnsson {i + 1}", "company": "Företagsnamnet Aktiebolag"} for i in range(12)]
    line = render_channel_context_notes(rep_ctx(participants, "branschmässa i Göteborg"))
    assert line is not None
    assert _len(line) <= CHANNEL_CONTEXT_NOTES_MAX
    assert re.search(r"… och \d+ till", line)
    assert "Deltagare Efternamnsson 1 (Företagsnamnet Aktiebolag)" in line
    assert "Deltagare Efternamnsson 12" not in line
    match = re.search(r"… och (\d+) till", line)
    assert match is not None
    printed = len([p for p in participants if f"{p['name']} ({p['company']})" in line])
    assert printed + int(match.group(1)) == len(participants)
    assert re.search(r"\(Företagsnamnet Aktiebolag\) … och \d+ till", line)
    assert "Syfte: branschmässa i Göteborg" in line

  def test_keeps_at_least_one_participant_even_when_the_line_still_overflows_then_caps_free_text(self) -> None:
    ctx = rep_ctx([{"name": "Anna Berg", "company": "Volvo"}, {"name": "Bo Ek", "company": None}], "x" * 400)
    line = render_channel_context_notes(ctx)
    assert line is not None
    assert _len(line) <= CHANNEL_CONTEXT_NOTES_MAX
    assert "Representation: Anna Berg (Volvo)" in line
    assert line.endswith("…")

  def test_renders_user_note_alone(self) -> None:
    assert render_channel_context_notes({"channel": "whatsapp", "user_note": "Parkering vid kundbesök i Uppsala"}) == "Parkering vid kundbesök i Uppsala"

  def test_appends_user_note_after_the_representation_answer(self) -> None:
    ctx = rep_ctx([{"name": "Anna Berg", "company": "Volvo"}], "avtalslunch", user_note="Betald privat")
    assert render_channel_context_notes(ctx) == "Representation: Anna Berg (Volvo) · Syfte: avtalslunch · Betald privat"

  def test_falls_back_to_the_caption_only_when_nothing_else_exists_and_it_was_asked_for(self) -> None:
    caption_only = {"channel": "whatsapp", "caption": "Kvitto taxi till kundmöte"}
    assert render_channel_context_notes(caption_only, include_caption=True) == "Kvitto taxi till kundmöte"
    with_note = {"channel": "whatsapp", "caption": "Kvitto taxi till kundmöte", "user_note": "Resa till Arlanda"}
    assert render_channel_context_notes(with_note, include_caption=True) == "Resa till Arlanda"

  def test_leaves_the_caption_out_by_default(self) -> None:
    caption_only = {"channel": "whatsapp", "caption": "kvittot från igår, Annas sjukbesök, hon betalade"}
    assert render_channel_context_notes(caption_only) is None
    assert render_channel_context_notes(caption_only, include_caption=False) is None

  def test_renders_the_answered_parts_and_drops_the_caption_when_captions_are_off(self) -> None:
    ctx = rep_ctx([{"name": "Anna Berg", "company": "Volvo"}], "avtalslunch", caption="privat text som ingen granskat", user_note="Betald privat")
    line = render_channel_context_notes(ctx)
    assert line == "Representation: Anna Berg (Volvo) · Syfte: avtalslunch · Betald privat"
    assert "privat text som ingen granskat" not in line

  def test_caps_a_runaway_caption(self) -> None:
    line = render_channel_context_notes({"channel": "whatsapp", "caption": "k" * 500}, include_caption=True)
    assert line is not None
    assert _len(line) <= CHANNEL_CONTEXT_NOTES_MAX
    assert line.endswith("…")

  def test_returns_null_for_empty_input(self) -> None:
    assert render_channel_context_notes(None) is None
    assert render_channel_context_notes({"channel": "whatsapp"}) is None
    representation = {
      "participants": [{"name": "  ", "company": None}],
      "purpose": "  ",
      "event_date": None,
      "raw_answer": "nej",
      "answered_at": "2026-08-01T12:00:00Z",
    }
    assert render_channel_context_notes({"channel": "whatsapp", "caption": "ignorerad utan opt-in", "user_note": "", "representation": representation}) is None
    assert (
      render_channel_context_notes({"channel": "whatsapp", "caption": "   ", "user_note": "", "representation": representation}, include_caption=True) is None
    )

  def test_is_deterministic(self) -> None:
    ctx = rep_ctx([{"name": "Anna Berg", "company": "Volvo"}], "uppföljning av avtal", user_note="Kortköp")
    assert render_channel_context_notes(ctx) == render_channel_context_notes(ctx)
