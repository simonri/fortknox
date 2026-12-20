"""Which of the card numbers read off documents are the company's own cards (port of
src/lib/documents/bank-match/known-cards.ts).

A receipt's card (extracted_data.payment.cardLast4) is what the vision model read off a masked number, digit by digit,
and it can be wrong: a card ending 6776 read as 5905 (crm#1534). A read number is trusted as the card that paid only
when the company already knows that card:
  - a registered company card (cash_accounts, kind 'card', card_last4), or
  - a card its own bank rows name (the card token a statement prints, ./card-token.ts).
Any other number is a read number of an unknown card, however near a known one: it is never snapped to the card it
resembles. Matching does not use it (./refresh.ts) and the Inkorg shows it as read, not as fact.

Server only (a session); the pure token reading is ./card-token.ts. The TS read the bank rows of every card at once
(Promise.all); one session runs one statement at a time, so they are read one after another, which answers the same
set.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents import repository
from api.documents.bank_match.card_token import card_tokens_in, normalise_card_last4

# Bank rows read per card number to find the statement's own token for it.
STATEMENT_ROWS_PER_CARD = 20
# Card numbers checked per read, the first ones given (a list passes its newest items first); any past them counts as
# unknown. Seen 2026-10-30: a company's inbox names 2 distinct card numbers at the median, 13 at p99.
MAX_CARDS_CHECKED = 20


def read_card_of(extracted: object) -> str | None:
  """The card number a reading says paid it (extracted_data.payment.cardLast4), or None."""
  payment = extracted.get("payment") if isinstance(extracted, Mapping) else None
  return normalise_card_last4(payment.get("cardLast4") if isinstance(payment, Mapping) else None)


def read_card_known(extracted: object, known: set[str] | frozenset[str]) -> bool | None:
  """Whether the card a reading names is one of `known`; None when it names none."""
  card = read_card_of(extracted)
  return None if card is None else card in known


def _error_message(error: Mapping[str, Any]) -> str:
  return str(error.get("message") or "")


async def read_known_cards(session: AsyncSession, company_id: Any, cards: Sequence[object]) -> set[str]:
  """The card numbers among `cards` the company knows; raises on a failed read."""
  wanted = list(dict.fromkeys(c for c in (normalise_card_last4(card) for card in cards) if c is not None))[:MAX_CARDS_CHECKED]
  known: set[str] = set()
  if len(wanted) == 0:
    return known

  accounts = await repository.fetch(
    session,
    "SELECT card_last4 FROM cash_accounts WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND kind = 'card'",
    {"c": str(company_id)},
  )
  if accounts.error is not None:
    raise RuntimeError(f"known cards: card account read failed: {_error_message(accounts.error)}")
  for account in accounts.rows:
    for card in account["card_last4"] or []:
      digits = normalise_card_last4(card)
      if digits and digits in wanted:
        known.add(digits)

  # The rest: does any bank row print it as a card? The four digits narrow the read; the token shape decides (an
  # amount or an order number holding the same digits is no card).
  for card in [c for c in wanted if c not in known]:
    rows = await repository.fetch(
      session,
      """
      SELECT merchant_name, description, original_description FROM transactions
      WHERE company_id = CAST(CAST(:c AS text) AS uuid)
        AND (merchant_name ILIKE :p OR description ILIKE :p OR original_description ILIKE :p)
      ORDER BY date DESC
      LIMIT :limit
      """,
      {"c": str(company_id), "p": f"%{card}%", "limit": STATEMENT_ROWS_PER_CARD},
    )
    if rows.error is not None:
      raise RuntimeError(f"known cards: bank row read failed: {_error_message(rows.error)}")
    texts = [row[column] for row in rows.rows for column in ("merchant_name", "description", "original_description")]
    if card in card_tokens_in(texts):
      known.add(card)
  return known
