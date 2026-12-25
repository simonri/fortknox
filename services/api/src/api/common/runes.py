"""Splitting a string into the characters a reader sees, as the `runes2` npm package does (MIT; the ics package folds its
lines by it). It walks UTF-16 code units, so it does here too: surrogate pairs, flags, skin tones, variation selectors and
ZWJ sequences stay whole."""

# The combining characters runes2 keeps with the character before them (its GRAPHEMES list).
_GRAPHEMES = frozenset({0x0308, 0x0937, 0x093F, 0x0BA8, 0x0BBF, 0x0BCD, 0x0E31, 0x0E33, 0x0E40, 0x0E49, 0x1100, 0x1161, 0x11A8})
_ZWJ = 0x200D
_CANCEL_TAG = (0xDB40, 0xDC7F)


def _code_point(units: list[int], i: int) -> int:
  """codePointFromSurrogatePair at `i`; -1 past the end."""
  if i < 0 or i + 1 >= len(units):
    return -1
  return ((units[i] - 0xD800) << 10) + (units[i + 1] - 0xDC00) + 0x10000


def _next_units(units: list[int], i: int) -> int:
  """How many code units make up the character at `i`."""
  if i >= len(units) - 1 or not 0xD800 <= units[i] <= 0xDBFF:
    return 1
  current, following = _code_point(units, i), _code_point(units, i + 2)
  if 0x1F1E6 <= current <= 0x1F1FF and 0x1F1E6 <= following <= 0x1F1FF:  # a country flag: two regional indicators
    return 4
  if current == 0x1F3F4 and 0xE0000 <= following <= 0xE007F:  # a subdivision flag: tags up to the cancel tag
    end = next((j for j in range(i, len(units) - 1) if (units[j], units[j + 1]) == _CANCEL_TAG), None)
    return 1 if end is None else end - i + 2
  if 0x1F3FB <= following <= 0x1F3FF:  # a skin tone
    return 4
  return 2


def runes(value: str) -> list[str]:
  if value.isascii():
    return list(value)
  raw = value.encode("utf-16-le", "surrogatepass")
  units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]

  def at(index: int) -> int:
    return units[index] if index < len(units) else -1

  result: list[str] = []
  i = increment = 0
  while i < len(units):
    increment += _next_units(units, i + increment)
    if at(i + increment) in _GRAPHEMES:
      increment += 1
    if 0xFE00 <= at(i + increment) <= 0xFE0F:
      increment += 1
    if 0x20D0 <= at(i + increment) <= 0x20FF:
      increment += 1
    if at(i + increment) == _ZWJ:
      increment += 1
      continue
    result.append(raw[2 * i : 2 * (i + increment)].decode("utf-16-le", "surrogatepass"))
    i += increment
    increment = 0
  return result
