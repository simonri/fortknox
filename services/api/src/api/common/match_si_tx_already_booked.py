"""The sentences for a refused booking of a bank row that is already booked; port of
src/lib/errors/match-si-tx-already-booked.ts (platform.api.10, ported early by platform.delta.04).

Lives outside the structured-errors registry, which carries the registry only; this reads nothing from it.
`details` is whatever the refusal carried (a mapping, or anything else, which names no verifikat).
"""

from collections.abc import Mapping
from typing import Any, TypedDict


class AlreadyBookedMessages(TypedDict):
  message_sv: str
  message_en: str


def _get(details: Any, key: str) -> Any:
  return details.get(key) if isinstance(details, Mapping) else None


def _voucher(details: Any) -> str | None:
  voucher = _get(details, "voucher")
  return voucher if isinstance(voucher, str) and voucher else None


def match_si_tx_already_booked_messages(details: Any) -> AlreadyBookedMessages | None:
  """The sentences for a refused match of a booked bank row that names its verifikat (details.voucher), or None when
  it names none (a concurrent booking)."""
  voucher = _voucher(details)
  if voucher is None:
    return None
  if _get(details, "storno_allowed") is True:
    return {
      "message_sv": f"Banktransaktionen är redan bokförd på verifikat {voucher}. Återför {voucher} (storno) och matcha, så bokförs betalningen bara en gång.",
      "message_en": f"The bank transaction is already booked on verifikat {voucher}, its own categorization. Reverse {voucher} (storno) and match, so the payment is booked once.",  # noqa: E501
    }
  return {
    "message_sv": f"Banktransaktionen är redan bokförd på verifikat {voucher}, så betalningen skulle bokföras två gånger. Koppla bort transaktionen från {voucher} eller rätta verifikatet först.",  # noqa: E501
    "message_en": f"The bank transaction is already booked on verifikat {voucher} (a samlingsverifikat, a split or a link to an existing verifikat), so matching it would book the payment twice. Unlink or correct that booking first, or link the invoice to {voucher}.",  # noqa: E501
  }


def match_invoice_tx_already_booked_messages(details: Any) -> AlreadyBookedMessages | None:
  """MATCH_INVOICE_TX_ALREADY_BOOKED: the customer door reverses nothing, so the sentence says how the row opens
  again, one way per shape (details.undo). The English names the API and the tool, for the agent that reads it."""
  voucher = _voucher(details)
  if voucher is None:
    return None
  undo = _get(details, "undo")
  if undo == "unlink":
    return {
      "message_sv": f"Banktransaktionen är kopplad till verifikat {voucher}, så betalningen skulle bokföras två gånger. Koppla bort den från {voucher} först. Verifikatet ligger kvar. Om {voucher} redan är betalningen: koppla fakturan till {voucher} i stället.",  # noqa: E501
      "message_en": f"The bank transaction is linked to verifikat {voucher}, so matching it would book the payment twice. Unlink it first (gnubok_reconcile_unmatch): the verifikat stays posted. If {voucher} already is this payment, link the invoice to it instead (gnubok_link_invoice_to_voucher).",  # noqa: E501
    }
  if undo == "reverse_voucher":
    return {
      "message_sv": f"Banktransaktionen ingår i verifikat {voucher}, så betalningen skulle bokföras två gånger. Återför {voucher} (storno) först: då kommer alla transaktioner på verifikatet tillbaka till Att bokföra. Om {voucher} redan är betalningen: koppla fakturan till {voucher} i stället.",  # noqa: E501
      "message_en": f"The bank transaction is booked inside verifikat {voucher}, so matching it would book the payment twice. Reverse {voucher} first (gnubok_reverse_journal_entry): every transaction on it returns to the worklist. If {voucher} already is this payment, link the invoice to it instead (gnubok_link_invoice_to_voucher).",  # noqa: E501
    }
  return {
    "message_sv": f"Banktransaktionen är redan bokförd på verifikat {voucher}, så betalningen skulle bokföras två gånger. Ångra bokföringen först: återför {voucher} (storno), så kommer transaktionen tillbaka till Att bokföra. Matcha den sedan mot fakturan.",  # noqa: E501
    "message_en": f"The bank transaction is already booked on verifikat {voucher}, so matching it would book the payment twice. Undo that booking first (gnubok_uncategorize_transaction, or POST /transactions/{{id}}/uncategorize), then match it again. If {voucher} already is this payment, link the invoice to it instead (gnubok_link_invoice_to_voucher).",  # noqa: E501
  }


# The codes a booking door answers the bank-row gate's "already booked" with, on the doors that pass the gate's `via`
# along in details.
_BANK_ROW_BOOKED_CODES = frozenset(
  {
    "TRANSACTION_ALREADY_CATEGORIZED",
    "MATCH_INVOICE_TX_ALREADY_BOOKED",
    "MATCH_SI_TX_ALREADY_BOOKED",
    "BATCH_TX_ALREADY_BOOKED",
    "BULK_BOOK_TX_ALREADY_BOOKED",
  }
)


def _named_bank_row_messages(details: Any) -> AlreadyBookedMessages | None:
  """A row only a posted verifikat names (details.via 'named', #203): the verifikat was booked from the row, but the
  write that links the two never landed, so the row still reads as unbooked. The sentence names what books it and
  both ways on: link the two, or reverse the verifikat and book again."""
  if _get(details, "via") != "named":
    return None
  voucher = _voucher(details)
  entry_id = _get(details, "journal_entry_id")
  entry_id = entry_id if isinstance(entry_id, str) else None
  sv = f"verifikat {voucher}" if voucher else "ett verifikat"
  en = f"verifikat {voucher}" if voucher else f"verifikat {entry_id}" if entry_id else "a posted verifikat"
  return {
    "message_sv": f"Banktransaktionen är redan bokförd på {sv}, som bokfördes från den men aldrig kopplades till den, så den skulle bokföras två gånger. Är verifikatet rätt bokföring: koppla det till transaktionen under Avstämning, Matcha manuellt. Annars: återför verifikatet (storno) och bokför transaktionen igen.",  # noqa: E501
    "message_en": f"The bank transaction is already booked on {en}, which was booked from it but never linked to it, so booking it again would count it twice. If that verifikat is this transaction's booking, link the two (gnubok_link_transaction_to_journal_entry, or POST /transactions/{{id}}/link-journal-entry). Otherwise reverse it (gnubok_reverse_journal_entry) and book the transaction again.",  # noqa: E501
  }


def bank_row_already_booked_messages(code: str, details: Any) -> AlreadyBookedMessages | None:
  """The sentences a refused booking of a booked bank row answers with, on every door that carries its code."""
  if code in _BANK_ROW_BOOKED_CODES:
    named = _named_bank_row_messages(details)
    if named:
      return named
  if code == "MATCH_SI_TX_ALREADY_BOOKED":
    return match_si_tx_already_booked_messages(details)
  if code == "MATCH_INVOICE_TX_ALREADY_BOOKED":
    return match_invoice_tx_already_booked_messages(details)
  return None
