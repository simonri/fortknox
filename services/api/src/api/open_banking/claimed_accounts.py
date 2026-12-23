"""Accounts of a consent that another of the user's companies already books (port of
src/extensions/general/enable-banking/lib/claimed-accounts.ts, ported early by banking.api.03).

At one-session banks (SEB) a single BankID consent returns every account the signer can see across all their
companies, so a reconnect from company A carries company B's accounts too. The callback stores those unchecked and
unmirrored with `claimed_by_company_id`; these helpers keep them out of the picker's main list (never dropped: a claim
is a strong hint, not proof of ownership).

An account counts as claimed elsewhere only while it is BOTH flagged and disabled here: an account that syncs in this
company must never be tucked out of sight.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.cash_accounts.mirror_card_account import is_mirror_card_account


def partition_by_claim[T: Mapping[str, Any]](accounts: Sequence[T]) -> tuple[list[T], list[T]]:
  """`{own, claimedElsewhere}` as `(own, claimed_elsewhere)`."""
  own: list[T] = []
  claimed_elsewhere: list[T] = []
  for account in accounts:
    if account.get("claimed_by_company_id") and account.get("enabled") is False:
      claimed_elsewhere.append(account)
    else:
      own.append(account)
  return own, claimed_elsewhere


def partition_accounts[T: Mapping[str, Any]](accounts: Sequence[T]) -> tuple[list[T], list[T], list[T]]:
  """partitionAccounts: `{own, claimedElsewhere, mirrorCards}` as a tuple, the one way every surface that lists a
  connection's accounts splits them (crm#1097). Mirror cards are taken out before the claim split, so no claim flag can
  put one behind the disclosure."""
  mirror_cards = [account for account in accounts if is_mirror_card_account(account)]
  own, claimed_elsewhere = partition_by_claim([account for account in accounts if not is_mirror_card_account(account)])
  return own, claimed_elsewhere, mirror_cards


def has_selectable_accounts(accounts: Any) -> bool:
  """Whether a consent leaves this company anything to pick: one account in the picker's main list, checked or not.
  False when every account is booked by another company (a login made for the wrong company), when the consent
  carries only a card account that mirrors the main account, or when it carries none (or the value is not a list)."""
  if not isinstance(accounts, list):
    return False
  return len(partition_accounts(accounts)[0]) > 0


def describe_mirror_cards(cards: Sequence[Mapping[str, Any]]) -> str:
  """describeMirrorCards: one Swedish line for the card accounts partition_accounts sets aside. Empty for an empty list."""
  if not cards:
    return ""
  names = ", ".join(str(card.get("name")) for card in cards)
  return f"{'Kortkontot' if len(cards) == 1 else 'Kortkontona'} {names} hämtas inte: kortköpen finns redan på huvudkontot."


def describe_claimed_elsewhere(accounts: Sequence[Mapping[str, Any]]) -> str:
  """One Swedish line summarising the hidden accounts, e.g. "2 konton synkas i Testbrand AB", or "3 konton synkas i
  andra bolag" when the claimants differ (or a name is missing). Empty for an empty list."""
  if not accounts:
    return ""
  noun = "konto" if len(accounts) == 1 else "konton"
  ids: set[str] = set()
  names: list[str] = []
  anonymous = False
  for account in accounts:
    if account.get("claimed_by_company_id"):
      ids.add(account["claimed_by_company_id"])
    name = account.get("claimed_by_company_name")
    if name:
      if name not in names:
        names.append(name)
    else:
      anonymous = True
  if len(ids) == 1 and len(names) == 1 and not anonymous:
    return f"{len(accounts)} {noun} synkas i {names[0]}"
  return f"{len(accounts)} {noun} synkas i {'ett annat bolag' if len(accounts) == 1 else 'andra bolag'}"
