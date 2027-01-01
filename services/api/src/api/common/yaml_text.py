"""js-yaml 4's spelling of a string (lib/dumper.js writeScalar), where a file written by Accounted and by Fortknox must be the
same text: plain when it reads back as the same string, single quotes when it would not, a literal block when it has several
lines. PyYAML quotes and wraps by YAML 1.1's rules."""

import re
from typing import Final

CORE_SCALARS: Final[dict[str, re.Pattern[str]]] = {
  "null": re.compile(r"(?:~|null|Null|NULL|)\Z"),
  "bool": re.compile(r"(?:true|True|TRUE|false|False|FALSE)\Z"),
  "number": re.compile(
    r"(?:[-+]?(?:0b[01]+|0x[0-9a-fA-F]+|0o[0-7]+|[0-9]+)|[-+]?[0-9]+(?:\.[0-9]*)?(?:[eE][-+]?[0-9]+)?|\.[0-9]+(?:[eE][-+]?[0-9]+)?"
    + r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))\Z"
  ),
  "timestamp": re.compile(
    r"[0-9]{4}-(?:[0-9]{2}-[0-9]{2}|[0-9]{1,2}-[0-9]{1,2}(?:[Tt]|[ \t]+)[0-9]{1,2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]*)?"
    + r"(?:[ \t]*(?:Z|[-+][0-9]{1,2}(?::[0-9]{2})?))?)\Z"
  ),
}
"""The plain scalars js-yaml 4 reads as something other than text."""

_DEPRECATED: Final = re.compile(r"(?:y|Y|yes|Yes|YES|on|On|ON|n|N|no|No|NO|off|Off|OFF|[-+]?[0-9_]+(?::[0-9_]+)+(?:\.[0-9_]*)?)\Z")
_NOT_PRINTABLE: Final = re.compile("[^\n\x20-\x7e\xa1-\u2027\u202a-\ud7ff\ue000-\ufefe\uff00-\ufffd\U00010000-\U0010ffff]")
_FIRST_NOT_PLAIN: Final = frozenset(" -?:,[]{}#&*!|=>'\"%@`")
_NOT_PLAIN: Final = re.compile(r": | #|:\Z")
_ESCAPES: Final[dict[str, str]] = {
  "\x00": "\\0", "\x07": "\\a", "\x08": "\\b", "\t": "\\t", "\n": "\\n", "\x0b": "\\v", "\x0c": "\\f", "\r": "\\r", "\x1b": "\\e", '"': '\\"',
  "\\": "\\\\", "\x85": "\\N", "\xa0": "\\_", "\u2028": "\\L", "\u2029": "\\P",
}  # fmt: skip


def _escaped(char: str) -> str:
  if char in _ESCAPES:
    return _ESCAPES[char]
  if not _NOT_PRINTABLE.match(char):
    return char
  return f"\\x{ord(char):02X}" if ord(char) <= 0xFF else f"\\u{ord(char):04X}"


def yaml_string(value: str) -> str:
  """A string as js-yaml's dump writes it for a key of a top-level map, with no line width (lineWidth: -1)."""
  if not value:
    return "''"
  if _DEPRECATED.match(value):
    return f"'{value}'"
  if _NOT_PRINTABLE.search(value):
    return f'"{"".join(map(_escaped, value))}"'
  if "\n" in value:
    indicator = "2" if value.lstrip("\n").startswith(" ") else ""
    chomp = "-" if not value.endswith("\n") else "+" if value.endswith("\n\n") or value == "\n" else ""
    block = "\n".join(f"  {line}" if line else line for line in value.split("\n"))
    return f"|{indicator}{chomp}\n{block.removesuffix(chr(10))}"
  plain = value[0] not in _FIRST_NOT_PLAIN and value[-1] != " " and not _NOT_PLAIN.search(value)
  if plain and value != "<<" and not any(pattern.match(value) for pattern in CORE_SCALARS.values()):
    return value
  return "'" + value.replace("'", "''") + "'"
