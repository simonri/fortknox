"""Ground a quote on its page (port of src/lib/documents/extract/locate.ts)."""

import unicodedata
from math import ceil
from typing import Any, TypedDict

from api.documents.extract.fields import Box


class WordBox(TypedDict):
  """lib/documents/read/types.ts WordBox: one text run of a locally read page and its box in PDF points."""

  t: str
  x0: Any
  y0: Any
  x1: Any
  y1: Any


class PageText(TypedDict):
  """A stored page as the grounding step needs it."""

  pageNo: int
  text: str
  words: list[WordBox] | None


def tokens(s: str) -> list[str]:
  """`s.toLowerCase().split(/[^\\p{L}\\p{N}]+/u).filter(Boolean)`."""
  out: list[str] = []
  current: list[str] = []
  for ch in s.lower():
    if unicodedata.category(ch)[0] in "LN":
      current.append(ch)
    elif current:
      out.append("".join(current))
      current = []
  if current:
    out.append("".join(current))
  return out


def locate_quote(pages: list[PageText], quote: str | None, claimed_page: int | None) -> dict[str, Any]:
  """Ground a quote: the page whose text contains it (the model's page claim is tried first and corrected when wrong)
  and, when the page was read locally, the region covering the quoted words. A quote the model paraphrased falls back
  to its first half; one that matches nowhere keeps the claimed page. `{page, bbox}`."""
  quoted = tokens(quote) if quote else []
  if not quoted:
    return {"page": claimed_page, "bbox": None}
  claimed_first = sorted(pages, key=lambda p: (p["pageNo"] != claimed_page, p["pageNo"]))
  needles = [quoted, quoted[: ceil(len(quoted) / 2)]] if len(quoted) >= 4 else [quoted]
  for needle in needles:
    page = next((p for p in claimed_first if _index_of_run(tokens(p["text"]), needle) != -1), None)
    if page is not None:
      return {"page": page["pageNo"], "bbox": _box_for(page["words"], needle) if page["words"] else None}
  return {"page": claimed_page, "bbox": None}


def _index_of_run(haystack: list[str], needle: list[str]) -> int:
  """Where `needle` first occurs as a contiguous run in `haystack`, or -1."""
  for i in range(len(haystack) - len(needle) + 1):
    if haystack[i : i + len(needle)] == needle:
      return i
  return -1


def _box_for(words: list[WordBox], needle: list[str]) -> Box | None:
  """The union of the boxes of the text runs the quoted words fall in."""
  flat = [(t, run) for run, w in enumerate(words) for t in tokens(w["t"])]
  start = _index_of_run([t for t, _ in flat], needle)
  if start == -1:
    return None
  runs = list(dict.fromkeys(run for _, run in flat[start : start + len(needle)]))
  boxes = [words[run] for run in runs]
  return {
    "x0": min(b["x0"] for b in boxes),
    "y0": min(b["y0"] for b in boxes),
    "x1": max(b["x1"] for b in boxes),
    "y1": max(b["y1"] for b in boxes),
  }
