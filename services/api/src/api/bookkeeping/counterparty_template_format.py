"""Pure counterparty-template helpers (port of src/lib/bookkeeping/counterparty-template-format.ts): the display form of
a normalized counterparty name and the id convention that tells a counterparty template from a catalog template."""

# Swedish company suffixes that should be uppercased
_UPPER_SUFFIXES: frozenset[str] = frozenset({"ab", "hb", "kb", "ek", "ef", "uf"})

COUNTERPARTY_PREFIX = "counterparty:"


def _capitalize(w: str) -> str:
  if not w:
    return w
  # charAt(0) is one UTF-16 code unit: an astral first character is half a surrogate pair, which toUpperCase leaves.
  if ord(w[0]) > 0xFFFF:
    return w
  return w[0].upper() + w[1:]


def format_counterparty_name(name: str) -> str:
  """Capitalize a normalized counterparty name for display: "telia sverige ab" -> "Telia Sverige AB"."""
  return " ".join(w.upper() if w in _UPPER_SUFFIXES else _capitalize(w) for w in name.split(" "))


def is_counterparty_template_id(id_: str) -> bool:
  return id_.startswith(COUNTERPARTY_PREFIX)


def to_counterparty_template_id(id_: str) -> str:
  return COUNTERPARTY_PREFIX + id_
