"""The notice categories, their order and the shape of a notice (port of src/lib/notices/types.ts; the web's copy is
apps/web/src/lib/notices/types.ts)."""

from typing import Literal, NotRequired, TypedDict, get_args

# When each is active, and when it is done:
# - no_fiscal_year: zero fiscal_periods rows, so nothing can be booked. Company creation writes the first year, so only a
#   migration reset leaves a company here. Done: any fiscal period exists.
# - bank_connection_broken: bank_connections.status is 'expired' or 'error' (BankSyncStatusChip's "attention" state). Done: the
#   connection is renewed or removed.
# - bank_switch_needed: the switch campaign (api.transactions.bank_feed_switch_campaign) applies, and an active Enable Banking
#   connection at a bank Open Payments reaches has no Open Payments sibling. Past the deadline it reads as broken: the feed has
#   stopped. Done: switched, removed, or the campaign is off.
# - bank_switch_uncovered: the campaign applies, and an active Enable Banking connection's bank is one Open Payments does not
#   reach. Done: removed, or the campaign is off.
# - skv_disconnected: the user's skatteverket_tokens row is 'needs_reconsent', or expired with nothing left to refresh it with.
#   Done: a new BankID consent, or a disconnect (no row).
# - pos_connection_action: an active pos_connections row with health 'action_required'. Done: a fetch succeeds, or the venue is
#   disconnected.
# - backup_failing: a cloud-backup connection is 'needs_reauth', or its schedule's last_auto_sync_status is 'error'. Done:
#   re-authenticated, or the next auto-sync succeeds.
# - bank_connection_expiring: an active connection's consent runs out within (0, 14] days. Disjoint from broken by the status.
#   Done: renewed, or expired.
# - skv_unexplained: the latest skattekonto reconciliation summary leaves a difference above the drift tolerance. Done: a later
#   sync is within it, or the summary is gone.
# - other_account_hint: this account has no bookkeeping while a company with the same org number in another account has (#1231).
#   Done: it gets some, or the user switches.
type NoticeCategory = Literal[
  "no_fiscal_year",
  "bank_connection_broken",
  "bank_switch_needed",
  "bank_switch_uncovered",
  "skv_disconnected",
  "pos_connection_action",
  "backup_failing",
  "bank_connection_expiring",
  "skv_unexplained",
  "other_account_hint",
]

type NoticeSeverity = Literal["error", "warning"]

NOTICE_CATEGORIES: tuple[NoticeCategory, ...] = get_args(NoticeCategory.__value__)

NOTICE_PRIORITY: tuple[NoticeCategory, ...] = (
  # Without a fiscal year no entry can be posted at all, which outranks any degraded integration.
  "no_fiscal_year",
  "bank_connection_broken",
  # The switch has a date on it: below a connection that has failed, above one whose consent merely runs out.
  "bank_switch_needed",
  "bank_switch_uncovered",
  "skv_disconnected",
  # Sales that stop arriving are bookkeeping that goes missing; a backup is a copy.
  "pos_connection_action",
  "backup_failing",
  "bank_connection_expiring",
  "skv_unexplained",
  "other_account_hint",
)
"""A surface that shows one notice shows the first active one in this order."""


class Notice(TypedDict):
  """`id` is the category plus a state discriminator; a dismissal is stored against it, so it silences a state, never a
  category. Two rules keep dismissals honest:

  1. Stable per incident: the discriminator holds nothing the system re-stamps while the same incident lasts (a last-attempt
     timestamp), or a dismissed notice comes back daily.
  2. Reaped on recovery: get_company_notices deletes the caller's dismissals of a category that is healthy, matched by the
     `category:` prefix, so a new failure shows even under the same id. other_account_hint has no prefix and is never reaped.

  Several connections collapse to a count and a digest, so an id stays under the dismiss schema's cap."""

  id: str
  category: NoticeCategory
  severity: NoticeSeverity
  messageKey: str
  """Key in the web's `notices` messages."""
  messageParams: NotRequired[dict[str, str | int]]
  actionKey: str
  actionHref: str
