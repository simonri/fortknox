"""The bank side of a counterparty, for the graph (port of src/lib/arkiv/graph/merchant-key.ts): one key per merchant no matter how
the bank spelled it this month. Built on the mapping engine's normaliser and then stripped of what a bank statement adds
around a name (card numbers, "Kortköp", "Autogiro", references) and of legal suffixes, so "ALMI FÖRETAG Autogiro" and "ALMI
FÖRETAG" are one node, and a party called "Higgsfield Inc." is the same counterpart as the card text "HIGGSFIELD". Never a
match the resolver would refuse: the key is exact, not fuzzy."""

from api.bookkeeping.counterparty_templates import normalize_counterparty_name
from api.common.js_regex import js_re
from api.common.zod import js_length

NOISE = frozenset("kortköp kortkop autogiro pris betalning betalningar faktura swish kontaktlös contactless sub subscr subscription payment ref".split())
LEGAL = frozenset("ab aktiebolag hb kb inc ltd llc pbc bv b.v gmbh oy as aps sa srl corp co plc limited".split())
# Bank texts that name how money moved, not whom it moved to: a salary transfer typed by the owner ("LÖN Juli Anna
# Överföring VIA Internet"), the bank's own "Utbetalning", an own deposit or withdrawal. The payee of those is an
# employee, the owner or the company itself, never a merchant.
PAYMENT_WORDS = frozenset(
  "lön löner lon salary payroll överföring overforing utbetalning inbetalning insättning insattning uttag transfer egen eget bankgiro plusgiro".split()
)
_SPACES = js_re(r"\s+")
_TRAILING_STOPS = js_re(r"[.,*/]+$")
_NUMBER_OR_CARD = js_re(r"^(\d+|k\d{3,6})$")


def merchant_key(raw: str | None) -> str:
  if not raw:
    return ""
  words = [_TRAILING_STOPS.sub("", w) for w in _SPACES.split(normalize_counterparty_name(raw))]
  words = [w for w in words if w and not _NUMBER_OR_CARD.search(w) and w not in NOISE]
  while len(words) > 1 and words[-1] in LEGAL:
    words.pop()
  return " ".join(words)


def is_payment_text(key: str) -> bool:
  return any(w in PAYMENT_WORDS for w in key.split(" "))


def merchant_label(raw: str | None) -> str:
  """What the node is called: the cleaned key, each word capitalised, except an all-caps acronym kept short."""
  return " ".join(w.upper() if js_length(w) <= 3 else w[0].upper() + w[1:] for w in merchant_key(raw).split(" "))
