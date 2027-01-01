"""Port of src/lib/agent/categorize/read-shape.ts: the stored shape of the assistant's read and the pure helpers on it.

An AssistantRead is a dict with the columns of transaction_assistant_reads: {transaction_id, underlag_key, has_underlag,
account, category, vat_treatment, reverse_charge, reverse_charge_kind, confidence, model_confidence, agreement, from_candidate,
reasoning, candidates, model, prompt_sha256, updated_at?}. Its `candidates` keep Accounted's stored keys (account, label,
vatTreatment, vatUnknown?, source, confidence, matchReason?).
"""

from collections.abc import Mapping
from typing import Any

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.transactions.underlag_key import underlag_key_for

_FIRST_SENTENCE = js_re(r"^.*?[.!?](?=\s|$)")


def read_is_fresh(read: Mapping[str, Any], tx: Mapping[str, Any]) -> bool:
  """A read is fresh while the transaction still has the document it was read with."""
  key = read.get("underlag_key")
  return (None if key is None else str(key)) == underlag_key_for(tx)


def first_sentence(value: str) -> str:
  """The first sentence of the model's reasoning; the rest waits behind "Mer"."""
  trimmed = js_trim(value)
  found = _FIRST_SENTENCE.match(trimmed)
  return found[0] if found else trimmed


def read_leaves_moms_unknown(read: Mapping[str, Any]) -> bool:
  """Whether the read picked a candidate whose moms is unknown (vatUnknown) and read nothing in its place: its null
  treatment is no reading of none. Such a pick books through a review with the underlag's moms (with_unknown_vat), never
  as exempt."""
  if not read.get("account") or not read.get("from_candidate") or read.get("vat_treatment") is not None:
    return False
  picked = next((c for c in read["candidates"] if c["account"] == read["account"]), None)
  return picked is not None and picked.get("vatUnknown") is True
