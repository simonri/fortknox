"""The markup replacements the HTML-to-text helpers make on mail bodies (api.documents.read.text, the invoice inbox's
html_to_text and the Gmail body reader), in time that grows with the body (port of src/lib/documents/html-markup.ts).

As plain global regexes they give the right text, but markup that is never closed makes them search the rest of the
body again from every opening: a body of '<' repeated, or of '<!--' with no '-->', took seconds per 100 KB and many
minutes for a few MB. Each helper here gives exactly what its regex gave.
"""

import re
from typing import Literal

from api.common.js_regex import js_re


def replace_up_to_last_closer(text: str, pattern: re.Pattern[str], by: str, closer: str | re.Pattern[str]) -> str:
  """`pattern.sub(by, text)` for a pattern whose every match ends with `closer`. No match can end after the last
  closer, so the pattern runs on the text up to there, where every opening still has a closer ahead of it, and the
  rest is kept as it is."""
  cut = _end_of_last(text, closer)
  if cut < 0:
    return text
  return pattern.sub(lambda _: by, text[:cut]) + text[cut:]


def _end_of_last(text: str, closer: str | re.Pattern[str]) -> int:
  """Where the last occurrence of `closer` ends, or -1 when there is none."""
  if isinstance(closer, str):
    at = text.rfind(closer)
    return -1 if at < 0 else at + len(closer)
  end = -1
  for m in closer.finditer(text):
    end = m.end()
  return end


def js_ascii_i(source: str) -> re.Pattern[str]:
  """A JS regex with the `i` flag: without `u`, JS folds case only within ASCII for these patterns (Python's
  IGNORECASE alone would let U+017F match 's' and U+212A match 'k')."""
  return re.compile(js_re(source).pattern, re.IGNORECASE | re.ASCII)


# How an end tag closes a block: `attributes` is `</name` and anything up to the next '>' (`<\/name[^>]*>`), `spaces`
# is `</name`, whitespace and '>' (`<\/name\s*>`).
type BlockEnd = Literal["attributes", "spaces"]


def replace_blocks(text: str, tags: tuple[str, ...] | list[str], end: BlockEnd, by: str) -> str:
  """`re.sub(r'<(tags)\\b[^>]*>[\\s\\S]*?<\\/\\1 END', by, text, flags=re.I)`: every block from its opening tag to the
  first end tag of the same name, with END as `end` says. Tags are plain lowercase names. Once a block of one name
  cannot be closed, no later block of that name can be, so each name is searched to the end of the text at most
  once."""
  opening = js_ascii_i(f"<({'|'.join(tags)})\\b")
  end_tags = {tag: js_ascii_i(f"<\\/{tag}\\s*>" if end == "spaces" else f"<\\/{tag}") for tag in tags}
  unclosable: set[str] = set()
  out: list[str] = []
  start = 0
  position = 0
  while (m := opening.search(text, position)) is not None:
    position = m.end()
    tag = m.group(1).lower()
    if tag in unclosable:
      continue
    block_end = _end_of_block(text, m.end(), end_tags[tag], end)
    if block_end < 0:
      unclosable.add(tag)
      position = m.start() + 1
      continue
    out.append(text[start : m.start()] + by)
    start = block_end
    position = block_end
  return "".join(out) + text[start:]


def _end_of_block(text: str, after_name: int, end_tag: re.Pattern[str], end: BlockEnd) -> int:
  """Where the block whose opening tag name ends at `after_name` ends, or -1 when nothing closes it."""
  opening_end = text.find(">", after_name)
  if opening_end < 0:
    return -1
  m = end_tag.search(text, opening_end + 1)
  if m is None:
    return -1
  if end == "spaces":
    return m.end()
  close = text.find(">", m.end())
  return -1 if close < 0 else close + 1
