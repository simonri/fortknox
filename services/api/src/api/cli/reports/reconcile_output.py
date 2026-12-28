"""The files reports.script.01 writes: one JSON per company, findings.csv and summary.md."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from api.cli.reports.reconcile_types import ZERO, CompanyResult
from api.common.js_json import js_stringify, to_js_value

_COLUMNS = (
  "company_id",
  "org_number",
  "company",
  "archived",
  "sandbox",
  "reset_source",
  "entity_type",
  "period_id",
  "period",
  "check",
  "cause",
  "amount",
  "detail",
)
# localeCompare over the characters a check and a cause are made of.
_COLLATION = "\t_+0123456789abcdefghijklmnopqrstuvwxyz"


def write_result(companies_dir: Path, result: CompanyResult) -> None:
  (companies_dir / f"{result['company']['id']}.json").write_text(js_stringify(to_js_value(result)), encoding="utf-8")


def csv_cell(value: Any) -> str:
  cell = value if isinstance(value, str) else js_stringify(to_js_value(value))
  return '"' + cell.replace('"', '""') + '"' if any(c in cell for c in '",\n') else cell


def _fixed(amount: Decimal) -> str:
  """toFixed(2) of an amount that is whole öre already."""
  return f"{amount:.2f}"


def summarize(out_dir: Path) -> str:
  """findings.csv and summary.md from every company's JSON, earlier runs' included; returns the summary."""
  results = [json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal, parse_int=Decimal) for path in sorted((out_dir / "companies").glob("*.json"))]
  rows = [",".join(_COLUMNS)]
  by_key: dict[tuple[str, str], dict[str, Any]] = {}
  for result in results:
    company = result["company"]
    for f in result["findings"]:
      cells = [
        company["id"],
        company["org_number"] or "",
        company["name"],
        company["archived"],
        company["sandbox"],
        company["migration_reset_source"],
        company["entity_type"] or "",
        f["period_id"],
        f["period"],
        f["check"],
        f["cause"],
        _fixed(f["amount"]),
        f["detail"],
      ]
      rows.append(",".join(map(csv_cell, cells)))
      found = by_key.setdefault((f["check"], f["cause"]), {"companies": set(), "live": set(), "findings": 0, "abs": ZERO, "max": ZERO})
      found["companies"].add(company["id"])
      if not company["archived"] and not company["sandbox"] and not company["migration_reset_source"]:
        found["live"].add(company["id"])
      found["findings"] += 1
      found["abs"] += abs(f["amount"])
      found["max"] = max(found["max"], abs(f["amount"]))
  (out_dir / "findings.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")

  summary = "\n".join(
    [
      "# Report reconciliation",
      "",
      f"Companies checked: {len(results)}. Fiscal years checked: {sum(len(r['periods']) for r in results)}. Findings: {len(rows) - 1}.",
      "",
      "| check | cause | findings | companies | live companies | sum abs SEK | max abs SEK |",
      "|---|---|---:|---:|---:|---:|---:|",
      *(
        f"| {check} | {cause} | {v['findings']} | {len(v['companies'])} | {len(v['live'])} | {_fixed(v['abs'])} | {_fixed(v['max'])} |"
        for (check, cause), v in sorted(by_key.items(), key=lambda item: [_COLLATION.index(c) for c in "\t".join(item[0])])
      ),
      "",
    ]
  )
  (out_dir / "summary.md").write_text(summary, encoding="utf-8")
  return summary
