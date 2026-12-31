"""Turning a bank purchase into a Gmail search (port of src/extensions/general/mail/lib/gmail-query.ts).

Pure, because this is where recall is won or lost and it must be testable without a mailbox. The search runs provider-side
and only the hits come back: we never sync or index a mailbox, which is what keeps the feature inside Google's Limited Use
terms and inside GDPR data minimisation.
"""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from api.common.js_regex import js_re
from api.common.zod import js_length
from api.documents.html_markup import js_ascii_i
from api.mail.types import MailSearchQuery

# How far around the purchase date to look. Asymmetric on purpose: a receipt is normally emailed at or just after the
# purchase, while the bank may post the charge a few days late, so the mail can predate the transaction date.
DAYS_BEFORE: Final = 3
DAYS_AFTER: Final = 10

# Merchant tokens too generic to search on alone. The bank's description is not a merchant name: it is whatever the payer
# typed plus the rail it went over. "Lön Juli Anna Överföring via internet" searched for "Juli" matches most of a mailbox.
# Then payment rails and the bank's own boilerplate, and the months, Swedish and English, full and abbreviated.
STOPWORDS: Final = frozenset(
  """
  ab hb kb inc llc ltd gmbh oy pbc plc corp co the and och group sweden sverige international kortkop kortköp uttag betalning
  payment store shop www com
  överföring overforing internet via bankgiro plusgiro autogiro bgbet bg-bet insättning insattning inbetalning utbetalning
  europabetalning swish faktura invoice kortköputtag kortkoputtag
  januari februari mars april maj juni juli augusti september oktober november december
  january february march may june july august october
  jan feb mar apr jun jul aug sep sept okt oct nov dec
  """.split()
)

_WHITESPACE = js_re(r"\s+")
_OBVIOUS_NON_RECEIPT = js_ascii_i(r"\b(nyhetsbrev|newsletter|unsubscribe|prenumerera|kalender|calendar invite|inbjudan)\b")


def merchant_terms(merchant: str | None) -> list[str]:
  """The tokens worth searching for. Short and generic ones are dropped: a query for "ab" returns the whole mailbox."""
  if not merchant:
    return []
  return [t for t in _WHITESPACE.split(merchant) if js_length(t) >= 3 and t.lower() not in STOPWORDS][:3]


def amount_terms(amount: float | Decimal) -> list[str]:
  """The amount the way a receipt would write it, so the number itself becomes a search term: Swedish receipts write 1 234,50,
  most SaaS invoices 1234.50. Swedish invoices also group thousands with a space, and are findable by nothing else."""
  value = abs(Decimal(amount))
  two_dp = str(value.quantize(Decimal("0.01"), ROUND_HALF_UP))
  whole, decimals = two_dp.split(".")
  terms = [two_dp, f"{whole},{decimals}"]
  if value == value.to_integral_value():
    terms.append(str(int(value)))
  if len(whole) > 3:
    grouped = f"{int(whole):,}".replace(",", " ")
    terms += [f"{grouped},{decimals}", grouped]
  return list(dict.fromkeys(terms))


def _gmail_day(iso: str, days: int) -> str:
  return (date.fromisoformat(iso[:10]) + timedelta(days=days)).isoformat().replace("-", "/")


def build_gmail_query(query: MailSearchQuery) -> str:
  """The Gmail `q` for one purchase: a date window, then amount OR merchant.

  Deliberately an OR. The amount is the strongest signal a reconciliation has: dates drift because banks post late and mail
  gets forwarded, an amount does not, and Gmail indexes text inside PDF attachments. But a receipt billed in USD never
  contains the SEK figure the bank charged, and a bank descriptor frequently names nothing that appears in the receipt.

  `has:attachment` is not required by default: plenty of receipts are the mail body itself."""
  parts: list[str] = []
  # The hunt switches the window off: a forward carries the forwarding date, so windowing on the purchase date hides the very
  # mail we want. The model judges the hits instead.
  if query.get("useDateWindow") is not False:
    # Gmail's after: is exclusive.
    parts += [f"after:{_gmail_day(query['date'], -DAYS_BEFORE - 1)}", f"before:{_gmail_day(query['date'], DAYS_AFTER + 1)}"]

  aliases = [alias for raw in query.get("aliases") or [] if js_length(alias := raw.strip()) >= 2]
  names = aliases or merchant_terms(query["merchant"])
  parts.append(f"({' OR '.join(f'"{term}"' for term in [*amount_terms(query['amount']), *names])})")

  if query.get("requireAttachment"):
    parts.append("has:attachment")
  # Chats are never receipts.
  parts.append("-in:chats")
  return " ".join(parts)


def looks_like_receipt(subject: str | None, sender: str | None) -> bool:
  """Cheap pre-filter on a hit before spending a model call on it: Gmail's OR query is broad by design, so anything that looks
  like a newsletter or a calendar notice is dropped here."""
  return _OBVIOUS_NON_RECEIPT.search(f"{subject or ''} {sender or ''}") is None
