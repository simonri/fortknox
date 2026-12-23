"""The rules of a company's attest policy for supplier invoices, pure: port of src/lib/supplier-invoices/attest-policy.ts
(ported early by purchasing.delta.02).

The policy (company_attest_policies) says who attests, from which amount, whether one or all must, whether two must
from an amount, who gives a förattest first (by project or not), and who stands in for whom today. Every reader and the
one writer (attest_decision_rpc.attest_supplier_invoice) decides through these functions.

Facts, records and results are dicts with the TS's keys, so a result goes out on the wire as it is. A policy is the
dict of attest_policy_read.to_policy; the optional keys (`pre_attesters`, `project_attesters`, `substitutes`) are
present only when they name someone.
"""

import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Final

from api.currency.currency_utils import sek_of_foreign
from api.dimensions.resolver import DIM_PROJECT, merge_dimension_bags
from api.money import round_ore, to_double
from api.supplier_invoices.lifecycle import company_attests_supplier_invoices

type AttestLimits = Mapping[str, Decimal | None]

ATTEST_COMMENT_MAX: Final = 1000
ATTEST_MAX_ATTESTERS: Final = 50
# How many projects may name their own förattestants (attest_project_attesters_valid).
ATTEST_MAX_PROJECTS: Final = 500
# The longest substitution, in days between its first and last day.
ATTEST_SUBSTITUTE_MAX_DAYS: Final = 366

NO_ATTEST_POLICY: Final[Mapping[str, Any]] = {
  "enabled": False,
  "threshold_amount": None,
  "mode": "any",
  "attesters": [],
  "preparer_may_attest": False,
  "two_step_from_sek": None,
  "updated_by": None,
  "updated_at": None,
}


def invoice_total_sek(invoice: Mapping[str, Any]) -> Decimal | None:
  """The invoice's total in SEK, to the öre: the stored SEK total when there is one, the total itself for a SEK
  invoice, the total at the invoice's rate otherwise. None when a foreign invoice has no rate: the threshold and the
  limits cannot be judged."""
  total_sek = invoice.get("total_sek")
  if total_sek is not None and math.isfinite(to_double(total_sek)):
    return round_ore(abs(total_sek))
  if invoice.get("currency") == "SEK":
    return round_ore(abs(invoice["total"]))
  rate = invoice.get("exchange_rate")
  if rate is None or not math.isfinite(to_double(rate)) or rate <= 0:
    return None
  return Decimal(sek_of_foreign(abs(invoice["total"]), rate))


def attest_limit_of(limits: AttestLimits | None, user_id: str) -> Decimal | None:
  """The person's limit; None = no limit."""
  return limits.get(user_id) if limits else None


def limit_covers(limit: Decimal | None, amount_sek: Decimal | None) -> bool:
  """No limit covers everything, and an amount that cannot be judged only that."""
  if limit is None:
    return True
  return amount_sek is not None and amount_sek <= limit


def attest_levels_on(policy: Mapping[str, Any], limits: AttestLimits | None) -> bool:
  """Levels are on when the policy asks for two attesters from an amount or one of its attesters has a limit."""
  if policy.get("two_step_from_sek") is not None:
    return True
  return any(attest_limit_of(limits, user_id) is not None for user_id in policy["attesters"])


def attest_steps_required(policy: Mapping[str, Any], amount_sek: Decimal | None) -> int:
  """How many different attesters the invoice needs: two at or above the two-step amount (and when its amount cannot
  be judged), else one."""
  two_step = policy.get("two_step_from_sek")
  if two_step is None:
    return 1
  return 2 if amount_sek is None or amount_sek >= two_step else 1


def _key_ceiling_of(key_ceiling: Decimal | None) -> Decimal | None:
  return key_ceiling if key_ceiling is not None and key_ceiling.is_finite() and key_ceiling > 0 else None


def effective_attest_limit(
  policy: Mapping[str, Any], user_id: str, *, limits: AttestLimits | None = None, via_key: bool = False, key_ceiling: Decimal | None = None
) -> Decimal | None:
  """The limit that applies to this person's attest: their own, and through a key with levels on also the key's
  ceiling, whichever is lower."""
  own = attest_limit_of(limits, user_id)
  if not via_key or not attest_levels_on(policy, limits):
    return own
  known = [limit for limit in (own, _key_ceiling_of(key_ceiling)) if limit is not None]
  return min(known) if known else None


def invoice_needs_attest(policy: Mapping[str, Any], accounting_method: str | None, invoice: Mapping[str, Any]) -> bool:
  """The policy is on, the company keeps faktureringsmetoden, the invoice is a payable (not a credit note) and its
  total in SEK is at or above the threshold. A foreign invoice without a rate fails closed: it needs attest."""
  if not company_attests_supplier_invoices(accounting_method, policy["enabled"]):
    return False
  if invoice.get("is_credit_note"):
    return False
  if policy.get("threshold_amount") is None:
    return True
  sek = invoice_total_sek(invoice)
  return sek is None or sek >= policy["threshold_amount"]


def _eligible_among(policy: Mapping[str, Any], invoice: Mapping[str, Any], ids: Iterable[str], active_members: Collection[str] | None) -> list[str]:
  """`ids` without the registrant unless the policy lets the registrant attest, and only those still active."""
  return [
    user_id
    for user_id in dict.fromkeys(ids)
    if (policy["preparer_may_attest"] or user_id != invoice["user_id"]) and (active_members is None or user_id in active_members)
  ]


def eligible_attesters(policy: Mapping[str, Any], invoice: Mapping[str, Any], active_members: Collection[str] | None = None) -> list[str]:
  """The policy's attesters who may attest this invoice (`active_members`: members whose attest can count; None = all
  of them count)."""
  return _eligible_among(policy, invoice, policy["attesters"], active_members)


def same_id_set(a: Sequence[str], b: Sequence[str]) -> bool:
  """The same people, in any order."""
  return sorted(a) == sorted(b)


def _bag_of(raw: Any) -> Mapping[str, Any] | None:
  return raw if isinstance(raw, Mapping) else None


def invoice_projects(default_dimensions: Any, lines: Sequence[Mapping[str, Any]]) -> list[str | None]:
  """The projects of an invoice for the förattest: the project each line books to, the line's dimension 6 merged over
  the invoice's (an empty line value clears it); an invoice without lines has its own. Distinct, None for a line
  without a project."""

  def project_of(line: Any) -> str | None:
    return (merge_dimension_bags(_bag_of(default_dimensions), _bag_of(line)) or {}).get(DIM_PROJECT)

  if not lines:
    return [project_of(None)]
  return list(dict.fromkeys(project_of(line.get("dimensions")) for line in lines))


def policy_routes_projects(policy: Mapping[str, Any]) -> bool:
  """The policy names förattestants per project: an invoice's projects decide its förattest."""
  return any(policy.get("project_attesters", {}).values())


def pre_attest_groups(policy: Mapping[str, Any], invoice: Mapping[str, Any]) -> list[dict[str, Any]]:
  """The förattest groups of an invoice (`{project, attesters}`): one per project on its lines that the policy names
  attesters for, then one of pre_attesters when a line has no project, or a project nobody is named for. Empty: no
  förattest, the invoice goes straight to the attesters."""
  routes = policy.get("project_attesters", {})
  fallback = policy.get("pre_attesters", [])
  groups: list[dict[str, Any]] = []
  unrouted = False
  for code in dict.fromkeys(invoice.get("projects") or [None]):
    routed = routes.get(code) if code is not None else None
    if routed:
      groups.append({"project": code, "attesters": list(dict.fromkeys(routed))})
    else:
      unrouted = True
  groups.sort(key=lambda group: group["project"])
  if unrouted and fallback:
    groups.append({"project": None, "attesters": list(dict.fromkeys(fallback))})
  return groups


def acts_for(policy: Mapping[str, Any], user_id: str) -> list[str]:
  """Whoever the user may act for today: themselves, then each attester whose substitute they are, in id order."""
  principals = {s["user_id"] for s in policy.get("substitutes", []) if s["substitute_user_id"] == user_id and s["user_id"] != user_id}
  return [user_id, *sorted(principals)]


def attests_at_any_step(policy: Mapping[str, Any], user_id: str) -> bool:
  """The user (or someone they stand in for today) is an attester or a förattestant (default or for any project)."""
  named = {*policy["attesters"], *policy.get("pre_attesters", []), *(i for ids in policy.get("project_attesters", {}).values() for i in ids)}
  return any(candidate in named for candidate in acts_for(policy, user_id))


def _attests_invoice(policy: Mapping[str, Any], groups: Sequence[Mapping[str, Any]], user_id: str) -> bool:
  return user_id in policy["attesters"] or any(user_id in group["attesters"] for group in groups)


def may_attest_refusal(policy: Mapping[str, Any], invoice: Mapping[str, Any], user_id: str, groups: Sequence[Mapping[str, Any]] | None = None) -> str | None:
  """mayAttest: why this user may not attest an invoice the policy requires attest for at any step ('not_attester',
  'registrant'), or None when they may. Which step and whose place is rule_on_approval's."""
  if groups is None:
    groups = pre_attest_groups(policy, invoice)
  if not any(_attests_invoice(policy, groups, candidate) for candidate in acts_for(policy, user_id)):
    return "not_attester"
  if not policy["preparer_may_attest"] and invoice["user_id"] == user_id:
    return "registrant"
  return None


def current_round(attestations: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
  """The decisions of the current round: everything after the latest rejection, oldest first."""
  ordered = sorted(attestations, key=lambda row: row["decided_at"])
  start = 0
  for index, row in enumerate(ordered):
    if row["decision"] == "rejected":
      start = index + 1
  return ordered[start:]


def latest_rejection(attestations: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
  """The latest rejection, if any: the comment the registrant reads."""
  return max((row for row in attestations if row["decision"] == "rejected"), key=lambda row: row["decided_at"], default=None)


def attest_slot_of(row: Mapping[str, Any]) -> str:
  """Whose approval a decision is: the attester a substitute acted for, else who made it."""
  return row.get("on_behalf_of") or row["user_id"]


def attest_progress(
  policy: Mapping[str, Any],
  accounting_method: str | None,
  invoice: Mapping[str, Any],
  attestations: Iterable[Mapping[str, Any]],
  active_members: Collection[str] | None = None,
  limits: AttestLimits | None = None,
) -> dict[str, Any]:
  """Where the attest of an invoice stands under the policy.

  A förattest first when the invoice has förattest groups: every group needs one approval by its eligible attesters.
  Then `any`: one approval by an eligible attester satisfies it, two different ones from the two-step amount, and at
  least one of them with a limit that covers the amount. `all`: every eligible attester must approve (and one of them
  must cover the amount). Approvals by people who are not (or no longer) eligible stay in the trail but do not count;
  an approval a substitute gave counts as the attester's.

  `remaining` are the eligible attesters whose approval would move the invoice on at the step it is at; `blocked` says
  nobody can complete the attest. `stage`, `pre_groups` and `pre_approved_by` are present only with förattest groups,
  `stand_ins` only when a substitute may give a missing approval."""
  required = invoice_needs_attest(policy, accounting_method, invoice)
  groups = pre_attest_groups(policy, invoice) if required else []
  decisions = current_round(attestations)
  approvals = [row for row in decisions if row["decision"] == "approved"]

  # The förattest: whose counts, and which groups it covers.
  eligible_in = [_eligible_among(policy, invoice, group["attesters"], active_members) for group in groups]
  pre_eligible = {user_id for ids in eligible_in for user_id in ids}
  pre_approved_by = list(dict.fromkeys(slot for row in approvals if row.get("stage") == "pre" and (slot := attest_slot_of(row)) in pre_eligible))
  pre_groups: list[dict[str, Any]] = []
  for group, eligible_ids in zip(groups, eligible_in, strict=True):
    by = next((user_id for user_id in pre_approved_by if user_id in group["attesters"]), None)
    pre_groups.append({**group, "eligible": eligible_ids, "approved_by": by, "done": by is not None})
  open_groups = [group for group in pre_groups if not group["done"]]
  pre_met = not open_groups

  # The attest: the attesters, less whoever gave a förattest this round.
  eligible = [user_id for user_id in eligible_attesters(policy, invoice, active_members) if user_id not in pre_approved_by] if required else []
  amount = invoice_total_sek(invoice)
  steps = attest_steps_required(policy, amount) if required else 1

  def covers(user_id: str) -> bool:
    return limit_covers(attest_limit_of(limits, user_id), amount)

  approved_by = list(dict.fromkeys(slot for row in approvals if row.get("stage") != "pre" and (slot := attest_slot_of(row)) in eligible))
  covering = any(covers(user_id) for user_id in approved_by)
  missing = [user_id for user_id in eligible if user_id not in approved_by]
  mode_met = len(approved_by) >= 1 if policy["mode"] == "any" else not missing
  satisfied = required and pre_met and bool(eligible) and mode_met and len(approved_by) >= steps and covering
  # Under `any`, a missing approval can come from anyone while the steps still need more people than the one covering
  # approval they need.
  open_to_anyone = steps - len(approved_by) - (0 if covering else 1) > 0
  if satisfied:
    remaining: list[str] = []
  elif not pre_met:
    remaining = [user_id for user_id in dict.fromkeys(i for group in open_groups for i in group["eligible"]) if user_id not in approved_by]
  elif policy["mode"] == "all" or open_to_anyone:
    remaining = missing
  else:
    remaining = [user_id for user_id in missing if covers(user_id)]
  final_needed = len(missing) if policy["mode"] == "all" else max(steps - len(approved_by), 0 if covering else 1)
  progress: dict[str, Any] = {
    "required": required,
    "mode": policy["mode"],
    "satisfied": satisfied,
    "approved_by": approved_by,
    "remaining": remaining,
    "eligible": eligible,
    "blocked": required and (any(not group["eligible"] for group in open_groups) or len(eligible) < steps or not any(covers(user_id) for user_id in eligible)),
    "amount_sek": amount,
    "steps": steps,
    "approvals_needed": 0 if not required or satisfied else final_needed + len(open_groups),
    "needs_covering": required and not satisfied and not covering,
  }
  if pre_groups:
    progress |= {"stage": "final" if pre_met else "pre", "pre_groups": pre_groups, "pre_approved_by": pre_approved_by}
  stand_ins = _stand_ins_for(policy, invoice, decisions, remaining, active_members)
  if stand_ins:
    progress["stand_ins"] = stand_ins
  return progress


def _stand_ins_for(
  policy: Mapping[str, Any],
  invoice: Mapping[str, Any],
  decisions: Sequence[Mapping[str, Any]],
  remaining: Sequence[str],
  active_members: Collection[str] | None,
) -> list[dict[str, str]]:
  """The substitutes who may give a missing approval in the place of someone in `remaining`: still members whose
  attest can count, not the registrant unless allowed, not one of `remaining` themselves, and not someone who already
  approved this round."""
  out: list[dict[str, str]] = []
  for substitution in policy.get("substitutes", []):
    principal, stand_in = substitution["user_id"], substitution["substitute_user_id"]
    if principal not in remaining or stand_in in remaining or stand_in == principal:
      continue
    if active_members is not None and stand_in not in active_members:
      continue
    if not policy["preparer_may_attest"] and stand_in == invoice["user_id"]:
      continue
    if any(row["decision"] == "approved" and row["user_id"] == stand_in for row in decisions):
      continue
    entry = {"user_id": stand_in, "for_user_id": principal}
    if entry not in out:
      out.append(entry)
  return out


def attest_askees(progress: Mapping[str, Any]) -> list[str]:
  """Everyone whose approval would move the invoice on: `remaining` and the substitutes standing in for them."""
  return list(dict.fromkeys([*progress["remaining"], *(s["user_id"] for s in progress.get("stand_ins", []))]))


def _refused(code: str, **extra: Any) -> dict[str, Any]:
  return {"kind": "refused", "code": code, **extra}


def rule_on_approval(
  policy: Mapping[str, Any],
  accounting_method: str | None,
  invoice: Mapping[str, Any],
  attestations: Sequence[Mapping[str, Any]],
  user_id: str,
  active_members: Collection[str] | None = None,
  *,
  limits: AttestLimits | None = None,
  via_key: bool = False,
  key_ceiling: Decimal | None = None,
) -> dict[str, Any]:
  """May this user approve the invoice now, and what does the approval do?

  `kind` is 'unrestricted' (the policy does not govern the invoice), 'refused' (`code`: ATTEST_NOT_ALLOWED with a
  reason, ATTEST_ALREADY_GIVEN, or ATTEST_LIMIT_EXCEEDED with `limit_sek` and `amount_sek`) or 'record' (`satisfies`
  says whether it completes the policy, `remaining_after` who is left, `step` its place in the round, `limit_sek` the
  limit that applied, `stage` the step with förattest groups, `on_behalf_of` the attester a substitute acts for).

  The approval takes the place of the first of the user and those they stand in for today whom the step the invoice is
  at still needs; at the attest step that person's limit applies."""
  if not invoice_needs_attest(policy, accounting_method, invoice):
    return {"kind": "unrestricted"}
  if active_members is not None and user_id not in active_members:
    return _refused("ATTEST_NOT_ALLOWED", reason="not_member")
  groups = pre_attest_groups(policy, invoice)
  refusal = may_attest_refusal(policy, invoice, user_id, groups)
  if refusal is not None:
    return _refused("ATTEST_NOT_ALLOWED", reason=refusal)
  if any(row["decision"] == "approved" and row["user_id"] == user_id for row in current_round(attestations)):
    return _refused("ATTEST_ALREADY_GIVEN")
  candidates = acts_for(policy, user_id)
  before = attest_progress(policy, accounting_method, invoice, attestations, active_members, limits)
  pre = before.get("stage") == "pre"
  used = [*before.get("pre_approved_by", []), *before["approved_by"]]
  # Who the step the invoice is at still needs.
  stage_set = {i for group in before["pre_groups"] if not group["done"] for i in group["eligible"]} if pre else set(before["eligible"])
  slot = next((candidate for candidate in candidates if candidate in stage_set and candidate not in used), None)
  if slot is None:
    if any(candidate in stage_set for candidate in candidates):
      return _refused("ATTEST_ALREADY_GIVEN")
    return _refused("ATTEST_NOT_ALLOWED", reason="other_step")
  amount = before["amount_sek"]
  applied: Decimal | None = None
  if not pre:
    applied = effective_attest_limit(policy, slot, limits=limits, via_key=via_key, key_ceiling=key_ceiling)
    if via_key and attest_levels_on(policy, limits) and not limit_covers(applied, amount):
      return _refused("ATTEST_LIMIT_EXCEEDED", reason="key_limit", limit_sek=applied, amount_sek=amount)
    own = attest_limit_of(limits, slot)
    if policy["mode"] == "any" and not limit_covers(own, amount):
      # Not covering: the approval counts only while the round has room for someone besides the covering approver it
      # still needs.
      covering = any(limit_covers(attest_limit_of(limits, i), amount) for i in before["approved_by"])
      if before["steps"] - len(before["approved_by"]) - (0 if covering else 1) <= 0:
        return _refused("ATTEST_LIMIT_EXCEEDED", reason="limit", limit_sek=own, amount_sek=amount)
  stage = "pre" if pre else "final"
  on_behalf_of = None if slot == user_id else slot
  approval = {"user_id": user_id, "decision": "approved", "decided_at": "9999-12-31T23:59:59.999Z", "stage": stage, "on_behalf_of": on_behalf_of}
  after = attest_progress(policy, accounting_method, invoice, [*attestations, approval], active_members, limits)
  ruling: dict[str, Any] = {
    "kind": "record",
    "satisfies": after["satisfied"],
    "remaining_after": after["remaining"],
    "step": len(used) + 1,
    "limit_sek": applied,
  }
  if groups:
    ruling["stage"] = stage
  if on_behalf_of is not None:
    ruling["on_behalf_of"] = on_behalf_of
  return ruling


def rule_on_rejection(
  policy: Mapping[str, Any], accounting_method: str | None, invoice: Mapping[str, Any], user_id: str, active_members: Collection[str] | None = None
) -> dict[str, Any]:
  """May this user reject the invoice? Whoever may approve at any step may reject at any step, also one who already
  approved in this round; without a policy that governs it anyone with write access. `on_behalf_of` names the attester
  a substitute rejects for."""
  if not invoice_needs_attest(policy, accounting_method, invoice):
    return {"kind": "unrestricted"}
  if active_members is not None and user_id not in active_members:
    return _refused("ATTEST_NOT_ALLOWED", reason="not_member")
  groups = pre_attest_groups(policy, invoice)
  refusal = may_attest_refusal(policy, invoice, user_id, groups)
  if refusal is not None:
    return _refused("ATTEST_NOT_ALLOWED", reason=refusal)
  slot = next(
    (
      candidate
      for candidate in acts_for(policy, user_id)
      if _attests_invoice(policy, groups, candidate) and _eligible_among(policy, invoice, [candidate], active_members)
    ),
    None,
  )
  if slot is None:
    return _refused("ATTEST_NOT_ALLOWED", reason="not_attester")
  return {"kind": "record"} if slot == user_id else {"kind": "record", "on_behalf_of": slot}


def payment_waits_for_attest(policy: Mapping[str, Any], accounting_method: str | None, invoice: Mapping[str, Any]) -> bool:
  """Payment must wait: the policy requires attest for the invoice and it has not been given. approved_at is the
  marker; payment never re-derives the round."""
  return not invoice.get("approved_at") and invoice_needs_attest(policy, accounting_method, invoice)
