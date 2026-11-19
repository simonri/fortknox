"""Parties, phase 0/1: shadow evaluation of the SELECTION step against document-anchored ground truth (port of
scripts/parties/eval-selection.ts; the command is `api.cli parties eval-selection`).

WHAT: after blocking, the resolver must decide which of at most six similar keys in the same company are the same
party as an anchor key, or none. Ground truth here needs no human: every key in the set carries an org number read by
OCR from an invoice linked to its voucher, so two keys are the same party exactly when their org numbers agree. The
draw is `api.cli parties draw-selection-gold`; keys that map to several org numbers are excluded because they are
ambiguous by construction.

Two selectors are scored on the same anchors:
  1. rules: a candidate is "same" when its core (AP prefix, supplier number and digit runs stripped) equals the
     anchor's core;
  2. the model behind get_ai_service().generate_structured, asked to return the indices of candidates that are the
     same organisation, or none.
Metrics are pair-level (same / different) precision and recall, plus the anchor-level "none" decision, because a
resolver that merges where it should not is the failure mode the July design warned about.

SAFETY: read-only. Reads a gitignored JSONL, writes a report next to the input. Never opens a database connection.

DATA PROCESSING: the model selector is opt-in (--llm). It sends the voucher key text and account numbers in the gold
file to get_ai_service(), the same configured provider the production categorizer already sends the same voucher
text to. Run it only where the AI configuration has been checked; without --llm the command scores the rules selector
alone and makes no network call.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from api.ai.types import AiUsage, GenerateStructuredRequest, StructuredSchema
from api.parties.ledger_key import core_key
from api.parties.shadow_eval import js_div, js_text, r4, read_jsonl, resolve_path, usage_json, write_report

DEFAULT_GOLD = "dev_docs/parties/golden/selection-2026-09-02.jsonl"

SYSTEM = """Du avgör identitet mellan motparter i svensk bokföring.
Du får ett ankare (en normaliserad verifikationstext från ett bolags bokföring) och upp till sex kandidater ur samma bolag som liknar det.
Svara med index för varje kandidat som är SAMMA organisation som ankaret, alltså samma juridiska person som skulle ha samma organisationsnummer. Olika bolag i samma koncern, franchisetagare med samma kedjenamn, eller ett företag och dess inkassobolag är INTE samma.
Leverantörsnummer inom parentes, fakturanummer och prefix som "levfakt" eller "leverantörsfaktura från" är brus, inte identitet.
Om ingen kandidat är samma organisation, svara med en tom lista. Gissa inte: hellre tom lista än en felaktig sammanslagning."""  # noqa: E501 (the prompt is kept whole, as in the TS)

JSON_SCHEMA: dict[str, Any] = {
  "type": "object",
  "properties": {"same": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 6}}},
  "required": ["same"],
  "additionalProperties": False,
}


def core(k: str) -> str:
  """The script's core(): the same regexes as lib/parties/ledger-key.ts coreKey (AP prefix, digit runs, legal-form
  words, non-letters), so the port shares api.parties.ledger_key.core_key."""
  return core_key(k)


def rules_select(a: dict[str, Any]) -> list[int]:
  ac = core(a["anchor_k"])
  if not ac:
    return []
  return [i for i, c in enumerate(a["candidates"]) if core(c["k"]) == ac]


def parse_response(value: Any) -> list[int]:
  """Out.parse: {same: [int 1..6]}; anything else raises."""
  if not isinstance(value, dict) or not isinstance(value.get("same"), list):
    raise ValueError("Invalid same_party response: same must be an array")
  out: list[int] = []
  for i in value["same"]:
    if not (isinstance(i, int | float) and not isinstance(i, bool) and float(i).is_integer() and 1 <= i <= 6):
      raise ValueError("Invalid same_party response: each index must be an integer from 1 to 6")
    out.append(int(i))
  return out


@dataclass(frozen=True, slots=True)
class ModelPicks:
  picks: list[int]
  usage: AiUsage
  model: str


def _acct(value: Any) -> str:
  return js_text(value) if value is not None else "?"


def selection_prompt(a: dict[str, Any]) -> str:
  head = (
    f'Ankare: "{js_text(a["anchor_k"])}" (exempel "{js_text(a.get("anchor_example"))}", '
    + f"konto {_acct(a.get('anchor_acct'))}, {js_text(a.get('anchor_n'))} verifikat)\n"
  )
  cands = "\n".join(
    f'[{i + 1}] "{js_text(c["k"])}" (exempel "{js_text(c.get("example"))}", '
    + f"konto {_acct(c.get('acct'))}, {js_text(c.get('n'))} verifikat, textlikhet {js_text(c.get('sim'))})"
    for i, c in enumerate(a["candidates"])
  )
  return head + "Kandidater:\n" + cands + "\nVilka kandidater är samma organisation som ankaret? Svara med index, eller tom lista."


async def model_select(service: Any, a: dict[str, Any]) -> ModelPicks:
  prompt = selection_prompt(a)
  last_error: BaseException | None = None
  for _attempt in range(2):
    try:
      r = await service.generate_structured(
        GenerateStructuredRequest(
          tier="assistant",
          system=SYSTEM,
          prompt=prompt,
          max_tokens=512,
          schema=StructuredSchema(name="same_party", description="Indices of candidates that are the same organisation", json_schema=JSON_SCHEMA),
        )
      )
      parsed = parse_response(r.value)
      picks = list(dict.fromkeys(i - 1 for i in parsed if 0 <= i - 1 < len(a["candidates"])))
      return ModelPicks(picks, r.usage, r.model)
    except Exception as e:
      last_error = e
  assert last_error is not None
  raise last_error


def score(anchors: list[dict[str, Any]], picks_by_anchor: dict[Any, list[int]]) -> dict[str, Any]:
  tp = fp = fn = tn = exact = pairs = 0
  none_tp = none_fp = none_fn = 0
  false_merges: list[dict[str, Any]] = []
  missed: list[dict[str, Any]] = []
  for a in anchors:
    picks = set(picks_by_anchor.get(a["rn"]) or [])
    truth = {i for i, c in enumerate(a["candidates"]) if c["org"] == a["anchor_org"]}
    ok = True
    for i, c in enumerate(a["candidates"]):
      pairs += 1
      p, t = i in picks, i in truth
      if p and t:
        tp += 1
      elif p and not t:
        fp += 1
        false_merges.append({"anchor": a["anchor_k"], "candidate": c["k"], "sim": c["sim"]})
      elif not p and t:
        fn += 1
        missed.append({"anchor": a["anchor_k"], "candidate": c["k"], "sim": c["sim"]})
      else:
        tn += 1
      if p != t:
        ok = False
    if ok:
      exact += 1
    pred_none, truth_none = not picks, not truth
    if pred_none and truth_none:
      none_tp += 1
    elif pred_none and not truth_none:
      none_fp += 1
    elif not pred_none and truth_none:
      none_fn += 1
  return {
    "anchors": len(anchors),
    "pairs": pairs,
    "pair_precision": r4(tp / max(1, tp + fp)),
    "pair_recall": r4(tp / max(1, tp + fn)),
    "pair_tnr": r4(tn / max(1, tn + fp)),
    "anchor_exact": r4(js_div(exact, len(anchors))),
    "none_precision": r4(none_tp / max(1, none_tp + none_fp)),
    "none_recall": r4(none_tp / max(1, none_tp + none_fn)),
    "false_merges": false_merges[:40],
    "missed": missed[:40],
  }


def score_line(name: str, s: dict[str, Any]) -> str:
  return (
    f"{name.ljust(16)} pair P {js_text(s['pair_precision'])} R {js_text(s['pair_recall'])} TNR {js_text(s['pair_tnr'])} | "
    + f"anchor exact {js_text(s['anchor_exact'])} | none P {js_text(s['none_precision'])} R {js_text(s['none_recall'])} "
    + f"(anchors {js_text(s['anchors'])}, pairs {js_text(s['pairs'])})"
  )


async def run(*, gold: str | None, out: str | None, limit: int, run_llm: bool, log: Callable[[str], None], service: Any = None) -> dict[str, Any]:
  """main(): score the rules selector (and with --llm the model), write the report, print the summary lines."""
  gold_path = resolve_path(gold or DEFAULT_GOLD)
  out_path = resolve_path(out) if out else gold_path.removesuffix(".jsonl") + ".eval.json"
  anchors: list[dict[str, Any]] = read_jsonl(gold_path)[:limit]  # .slice(0, limit): a negative limit counts from the end, as in JS

  truth_none = sum(1 for a in anchors if not any(c["org"] == a["anchor_org"] for c in a["candidates"]))
  log(f"anchors {len(anchors)}, pairs {sum(len(a['candidates']) for a in anchors)}, anchors with no true match {truth_none}")
  rules = {a["rn"]: rules_select(a) for a in anchors}
  report: dict[str, Any] = {"gold": gold_path, "rules_v0": score(anchors, rules)}
  if run_llm:
    if service is None:
      from api.ai import get_ai_service

      service = get_ai_service()
    picks: dict[Any, list[int]] = {}
    usages: list[Any] = []
    model = ""
    for i, a in enumerate(anchors, start=1):
      r = await model_select(service, a)
      picks[a["rn"]] = r.picks
      usages.append(usage_json(r.usage))
      model = r.model
      if i % 25 == 0:
        log(f"model: {i}/{len(anchors)}")
    report["model_zero_shot"] = {"model": model, "usages": usages, **score(anchors, picks)}
  write_report(out_path, report)
  log(score_line("rules_v0", report["rules_v0"]))
  if run_llm:
    log(score_line("model_zero_shot", report["model_zero_shot"]))
  log(f"report: {out_path}")
  return report
