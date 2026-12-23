"""What a link between a bank row and a verifikat teaches about its bank text (src/lib/transactions/link-learning.ts,
banking.api.19).

Behaving stub (PLAN 4.10) for reconciliation.delta.04: the bank engine hands every link it makes to the learner, which
never fails the link it learns from. Until banking.api.19 ports the module nothing is learned.
"""

from collections.abc import Sequence
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

type LinkTeaching = Literal["explicit", "automatic"]
"""LinkTeaching: a pair someone chose teaches at once, one the system chose only once it repeats."""


class BankLinkToLearn(TypedDict):
  transactionId: str
  journalEntryId: str


async def learn_from_bank_links(session: AsyncSession, company_id: Any, links: Sequence[BankLinkToLearn], teaching: LinkTeaching) -> dict[str, dict[str, Any]]:
  """learnFromBankLinks: `{transaction id: {outcome}}`; never raises."""
  return {link["transactionId"]: {"outcome": "failed"} for link in links}


async def learn_from_bank_link(session: AsyncSession, company_id: Any, link: BankLinkToLearn, teaching: LinkTeaching) -> dict[str, Any]:
  """learnFromBankLink: `{outcome}`; never raises."""
  return (await learn_from_bank_links(session, company_id, [link], teaching))[link["transactionId"]]
