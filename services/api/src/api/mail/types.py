"""What a mail search asks and answers (port of the shapes in src/lib/mail-search/service.ts). Keys are the TS's: the
receipt hunt reads them."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict


class MailSearchQuery(TypedDict):
  """What the hunt knows about the purchase it is trying to find a receipt for."""

  # Merchant tokens, already folded.
  merchant: str | None
  # Charged amount, always positive.
  amount: float
  currency: str
  # Purchase date, ISO.
  date: str
  # Merchant names likely to appear in the receipt itself, best first, searched in place of the raw descriptor: the bank
  # writes "ANTHROPIC* CLAUDE SUB", the receipt says "Anthropic".
  aliases: NotRequired[list[str]]
  # False searches the whole mailbox: a forwarded receipt is stamped when it was forwarded, maybe months after the purchase.
  useDateWindow: NotRequired[bool]
  # Only messages carrying a file.
  requireAttachment: NotRequired[bool]
  # Hits per mailbox.
  limit: NotRequired[int]


# Functional: "from" is a keyword.
MailCandidate = TypedDict(
  "MailCandidate",
  {
    "connectionId": str,
    # Mailbox the hit came from, so a proposal can say where it looked.
    "mailbox": str,
    "provider": Literal["gmail", "microsoft"],
    "messageId": str,
    "subject": str | None,
    "from": str | None,
    "receivedAt": str | None,
    "attachmentIds": list[str],
    "attachmentNames": NotRequired[list[str]],
    "snippet": NotRequired[str | None],
    # Readable body text, read once to extract fields and never stored: a forwarded receipt writes the original sender and
    # purchase date into its quoted header.
    "bodyText": NotRequired[str | None],
    # True when the message body is the receipt and there is no attachment to fetch.
    "bodyIsReceipt": bool,
  },
)
"""A message that might carry the receipt. Nothing is stored at this point: the hunt decides, and only a confirmed receipt is
ever persisted."""


class FetchedAttachment(TypedDict):
  filename: str
  mimeType: str
  bytes: bytes


@dataclass(frozen=True, slots=True)
class PreparedGrantRevocation:
  """The mailbox grants one person connected, read before their account is erased and revoked at the provider only once the
  erasure has succeeded."""

  # Best effort: never raises.
  revoke: Callable[[], Awaitable[None]]
  count: int = 0
