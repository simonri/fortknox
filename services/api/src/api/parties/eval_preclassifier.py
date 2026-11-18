"""Parties, phase 0: shadow evaluation of the key pre-classifier against the founder-labelled golden set (port of
scripts/parties/eval-preclassifier.ts; the command is `api.cli parties eval-preclassifier`).

WHAT: every counterparty key from the books must be routed before entity resolution: a real party, a category text,
payroll, an adjustment, an authority, a bank product, or an intermediary. This scores two candidate routers against
the founder's labels on the same held-out rows:
  1. the deterministic rule set (api.parties.classify, the product's own implementation), and
  2. the model behind get_ai_service().generate_structured, zero-shot and with twenty founder examples in the prompt.
Agreement is reported as strict label match plus, for the routing decision that matters (party vs not), true-positive
and true-negative rates, because failures are rare and raw agreement flatters.

SAFETY: read-only. Reads a gitignored JSONL, calls the AI service for the model variants, writes a JSON report next to
the input. It never opens a database connection. The golden rows contain customer voucher text; keep the report in
dev_docs as well.
"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from api.accounts.bas_data import BAS_REFERENCE
from api.ai.types import AiUsage, GenerateStructuredRequest, StructuredSchema
from api.parties.classify import PARTY_LABELS, PartyLabel, classify_key
from api.parties.shadow_eval import js_div, js_text, r4, read_jsonl, resolve_path, usage_json, utf8, write_report

LABELS = PARTY_LABELS

DEFAULT_GOLDEN = "dev_docs/parties/golden/golden-2026-09-02.jsonl"

SYSTEM = """Du sorterar nycklar från svensk bokföring innan de går vidare till motpartsmatchning.
Varje nyckel är en normaliserad verifikationstext från importerade verifikat, med exempeltext, dominerande BAS-konto, antal verifikat och antal bolag.
Sätt exakt en etikett per nyckel:
- party: en riktig motpart som bolaget betalar eller fakturerar (leverantör, butik, tjänst, kommun som fakturerar). Prefix som "levfakt", "leverantörsfaktura från", "levbet" betyder alltid party.
- category: bara en kostnadstext utan motpart i sig ("inköp av varor", "banktjänster", "fika", "diesel", "hyra momspliktig").
- payroll: lön, förmån, utlägg eller ersättning till en person.
- adjustment: periodisering, kostnadsföring, omföring, lagerförändring, nedskrivning, rättelse, valutaomräkning.
- authority: myndighet som mottagare av en avgift eller skatt (Skatteverket, Transportstyrelsen).
- bank: bankavgifter och bankprodukter.
- intermediary: betalväg eller marknadsplats som inte är den egentliga motparten.
- unsure: går inte att avgöra från texten.
En nyckel som nämner en leverantör men bokförts på ett kategorikonto är ändå party: identiteten avgörs här, kontot kommer från bokföringen.
Svara med exakt de id som frågan innehåller, inga andra."""  # noqa: E501 (the prompt is kept whole, as in the TS)

JSON_SCHEMA: dict[str, Any] = {
  "type": "object",
  "properties": {
    "labels": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "label": {"type": "string", "enum": list(LABELS)}},
        "required": ["id", "label"],
        "additionalProperties": False,
      },
    },
  },
  "required": ["labels"],
  "additionalProperties": False,
}


def _is_int(value: Any) -> bool:
  """z.number().int(): a finite number with no fraction (1.0 is 1 in JS); never a bool or a string."""
  return isinstance(value, int | float) and not isinstance(value, bool) and float(value).is_integer()


def parse_response(value: Any) -> list[tuple[int, PartyLabel]]:
  """ResponseSchema.parse: {labels: [{id: int, label: one of LABELS}]}; anything else raises."""
  if not isinstance(value, dict) or not isinstance(value.get("labels"), list):
    raise ValueError("Invalid key_labels response: labels must be an array")
  out: list[tuple[int, PartyLabel]] = []
  for item in value["labels"]:
    if not isinstance(item, dict) or not _is_int(item.get("id")) or item.get("label") not in LABELS:
      raise ValueError("Invalid key_labels response: each label needs an integer id and a known label")
    out.append((int(item["id"]), item["label"]))
  return out


def md5_hex(s: str) -> str:
  return hashlib.md5(utf8(s)).hexdigest()


@dataclass(frozen=True, slots=True)
class GoldenSet:
  rows: list[dict[str, Any]]
  examples: list[dict[str, Any]]
  example_ids: list[Any]
  eval_rows: list[dict[str, Any]]


def load_golden(path: str) -> GoldenSet:
  """The labelled rows, and the deterministic split: the 20 rows with the lowest md5(key) are few-shot examples;
  every classifier is scored on the remaining rows only."""
  rows = [r for r in read_jsonl(path) if isinstance(r, dict) and r.get("label") in LABELS]
  ordered = sorted(rows, key=lambda r: md5_hex(r["k"]))
  examples = ordered[:20]
  example_ids = list(dict.fromkeys(r["id"] for r in examples))
  seen = set(example_ids)
  eval_rows = [r for r in rows if r["id"] not in seen]
  return GoldenSet(rows, examples, example_ids, eval_rows)


def rule_label(row: dict[str, Any]) -> PartyLabel:
  return classify_key(row["k"], row.get("acct"))


def bas_name(acct: str | None) -> str:
  if not acct:
    return ""
  hit = next((a for a in BAS_REFERENCE if a["account_number"] == acct), None)
  return hit["account_name"] if hit else ""


def describe(r: dict[str, Any]) -> str:
  acct = r.get("acct")
  return (
    f'id {js_text(r["id"])}: nyckel "{js_text(r["k"])}" | exempel "{js_text(r.get("example"))}" | konto '
    + f"{js_text(acct) if acct is not None else '?'} {bas_name(acct)} | {js_text(r.get('n'))} verifikat | {js_text(r.get('cos'))} bolag"
  )


@dataclass(frozen=True, slots=True)
class ModelLabels:
  labels: dict[int, PartyLabel]
  usage: AiUsage
  model: str


async def model_labels(service: Any, batch: list[dict[str, Any]], few_shot: list[dict[str, Any]] | None) -> ModelLabels:
  shots = ""
  if few_shot is not None:
    shots = "Så här har grundaren märkt tjugo andra nycklar; följ samma bedömning:\n" + "\n".join(f"{describe(r)} => {r['label']}" for r in few_shot) + "\n\n"
  prompt = f"{shots}Märk följande {len(batch)} nycklar:\n" + "\n".join(describe(r) for r in batch)
  last_error: BaseException | None = None
  for _attempt in range(2):
    try:
      result = await service.generate_structured(
        GenerateStructuredRequest(
          tier="assistant",
          system=SYSTEM,
          prompt=prompt,
          max_tokens=4096,
          schema=StructuredSchema(name="key_labels", description="One label per key id", json_schema=JSON_SCHEMA),
        )
      )
      parsed = parse_response(result.value)
      valid = {r["id"] for r in batch}
      labels: dict[int, PartyLabel] = {}
      for id_, label in parsed:
        if id_ in valid and id_ not in labels:
          labels[id_] = label
      return ModelLabels(labels, result.usage, result.model)
    except Exception as e:
      last_error = e
  assert last_error is not None
  raise last_error


def score(pred: dict[Any, PartyLabel | None], subset: list[dict[str, Any]]) -> dict[str, Any]:
  strict = 0
  decided = [r for r in subset if r["label"] != "unsure"]
  strict_decided = 0
  tp = fn = tn = fp = 0
  per: dict[str, dict[str, int]] = {label: {"tp": 0, "fp": 0, "fn": 0} for label in LABELS}
  confusions: list[dict[str, Any]] = []
  for r in subset:
    p = pred.get(r["id"])
    if p == r["label"]:
      strict += 1
    else:
      confusions.append({"id": r["id"], "k": r["k"], "founder": r["label"], "predicted": p})
    if p:
      if p == r["label"]:
        per[p]["tp"] += 1
      else:
        per[p]["fp"] += 1
        per[r["label"]]["fn"] += 1
    else:
      per[r["label"]]["fn"] += 1
  for r in decided:
    p = pred.get(r["id"])
    if p == r["label"]:
      strict_decided += 1
    is_party = r["label"] == "party"
    pred_party = p == "party"
    if is_party and pred_party:
      tp += 1
    elif is_party and not pred_party:
      fn += 1
    elif not is_party and not pred_party:
      tn += 1
    else:
      fp += 1
  per_label: dict[str, Any] = {}
  for label in LABELS:
    a, b, c = per[label]["tp"], per[label]["fp"], per[label]["fn"]
    per_label[label] = {
      "precision": r4(a / (a + b)) if a + b > 0 else None,
      "recall": r4(a / (a + c)) if a + c > 0 else None,
      "support": sum(1 for r in subset if r["label"] == label),
    }
  return {
    "n": len(subset),
    "strict_agreement": r4(js_div(strict, len(subset))),
    "agreement_excluding_founder_unsure": r4(js_div(strict_decided, len(decided))),
    "party_tpr": r4(tp / max(1, tp + fn)),
    "party_tnr": r4(tn / max(1, tn + fp)),
    "per_label": per_label,
    "confusions": confusions,
  }


def score_line(name: str, s: dict[str, Any]) -> str:
  return (
    f"{name.ljust(16)} strict {js_text(s['strict_agreement'])}  excl-unsure {js_text(s['agreement_excluding_founder_unsure'])}  "
    + f"party TPR {js_text(s['party_tpr'])}  TNR {js_text(s['party_tnr'])}  (n={js_text(s['n'])})"
  )


async def run(*, golden: str | None, out: str | None, batch_size: int, run_llm: bool, log: Callable[[str], None], service: Any = None) -> dict[str, Any]:
  """main(): score the rules (and, unless --no-llm, the model zero-shot and few-shot), write the report, print the
  summary lines. Returns the report."""
  golden_path = resolve_path(golden or DEFAULT_GOLDEN)
  out_path = resolve_path(out) if out else golden_path.removesuffix(".jsonl") + ".eval.json"
  gs = load_golden(golden_path)
  log(f"golden rows {len(gs.rows)}, few-shot examples {len(gs.examples)}, scored rows {len(gs.eval_rows)}")

  rule_pred: dict[Any, PartyLabel | None] = {r["id"]: rule_label(r) for r in gs.eval_rows}
  report: dict[str, Any] = {
    "golden": golden_path,
    "scored_rows": len(gs.eval_rows),
    "example_ids": gs.example_ids,
    "rules_v0": score(rule_pred, gs.eval_rows),
  }

  if run_llm:
    if service is None:
      from api.ai import get_ai_service

      service = get_ai_service()
    for variant in ("zero_shot", "few_shot"):
      pred: dict[Any, PartyLabel | None] = {}
      usages: list[Any] = []
      model = ""
      for i in range(0, len(gs.eval_rows), batch_size):
        batch = gs.eval_rows[i : i + batch_size]
        res = await model_labels(service, batch, gs.examples if variant == "few_shot" else None)
        for r in batch:
          pred[r["id"]] = res.labels.get(r["id"])
        usages.append(usage_json(res.usage))
        model = res.model
        log(f"{variant}: batch {js_text(i / batch_size + 1)} done ({len(res.labels)}/{len(batch)} labelled)")
      report[f"model_{variant}"] = {"model": model, "usages": usages, **score(pred, gs.eval_rows)}

  write_report(out_path, report)
  log(score_line("rules_v0", report["rules_v0"]))
  if run_llm:
    log(score_line("model_zero_shot", report["model_zero_shot"]))
    log(score_line("model_few_shot", report["model_few_shot"]))
  log(f"report: {out_path}")
  return report
