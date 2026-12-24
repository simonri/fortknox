"""Shapes of the årsredovisning report as its JSON carries them (src/lib/bokslut/arsredovisning/types.ts). Holds the
notes; closing.api.03 ports the rest of the file."""

from typing import Any, NotRequired, TypedDict


class DepreciationPrinciple(TypedDict):
  """One row of the "Avskrivningar" note: a kind of asset and the period it is depreciated over."""

  # What the row is called ("Inventarier").
  label: str
  # The nyttjandeperiod as printed ("5 år", "3-5 år").
  period: str
  # The balance sheet post the assets are booked on (K2 concept), which names the taxonomy's table the row is tagged
  # as. None when no post covers the assets' account.
  post: str | None


class NoteEntry(TypedDict):
  # Note number per K2 convention (1 = redovisningsprinciper).
  number: int
  title: str
  # Supports newlines.
  body: str
  # Stable key on notes whose text the user may replace.
  key: NotRequired[str]
  # The generated text, present only when the user replaced the body.
  generated_body: NotRequired[str]
  # The rows of the K2 "Avskrivningar" note per balance sheet post, which the iXBRL document tags; the body carries
  # them as text. Absent on every other note and on versions locked before it existed.
  depreciationPrinciples: NotRequired[list[DepreciationPrinciple]]
  # The K2 note on anläggningstillgångar as tables per balance sheet post (k2-fixed-asset-note.ts FixedAssetNoteTable).
  fixedAssets: NotRequired[list[dict[str, Any]]]
