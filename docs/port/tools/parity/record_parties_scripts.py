"""Record the parties.script.01 oracle: the reports Accounted's shadow evaluations write (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_parties_scripts.py  # writes parties/scripts_*.{input.jsonl,expected.json.gz}

Generates seeded synthetic inputs (no customer data: invented keys, labels, org numbers), runs
scripts/parties/eval-preclassifier.ts --no-llm and scripts/parties/eval-selection.ts (rules only) in the parity copy
with `--env /dev/null`, and records each report file as written plus the script's stdout. The absolute input path the
reports and stdout carry is replaced by `<INPUT>` and the report path by `<OUT>`; dotenv's own
"injected env" banner is dropped from stdout.

| Fixture (under parties/)                     | TS                                    | Python                             |
| -------------------------------------------- | ------------------------------------- | ---------------------------------- |
| scripts_golden.expected.json.gz              | eval-preclassifier.ts --no-llm        | api.parties.eval_preclassifier.run |
| scripts_golden_all_unsure.expected.json.gz   | eval-preclassifier.ts (NaN agreement) | api.parties.eval_preclassifier.run |
| scripts_selection.expected.json.gz           | eval-selection.ts                     | api.parties.eval_selection.run     |
| scripts_selection_limit_*.expected.json.gz   | eval-selection.ts --limit 0 / -3      | api.parties.eval_selection.run     |
"""

import gzip
import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
OUT_DIR = ROOT / "services/api/src/api/tests/parity/parties"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
PARITY = Path(os.environ.get("PARITY_DIR") or CACHE / "fortknox" / "accounted-parity")

LABELS = ["party", "category", "payroll", "adjustment", "authority", "bank", "intermediary", "unsure"]
KEYS = [
  "levfakt beijer byggmaterial",
  "leverantörsfaktura från loopia",
  "inköp av varor",
  "löneutbetalning anställd",
  "periodisering av leverantörsfaktura",
  "bolagsverket",
  "skatteverket",
  "baspaket bank",
  "avgift amex",
  "klarna",
  "zettle utbetalning",
  "försäljning via swish",
  "fika",
  "diesel",
  "google ads",
  "pleo",
  "folksam pension",
  "transportstyrelsen fordonsskatt",
  "kostnadsföring",
  "lagerförändring",
  "omföring",
  "telia sverige",
  "vattenfall eldistribution",
  "jämtkraft",
  "hyra momspliktig",
  "banktjänster",
  "kvitto ica maxi",
  "levbet fortnox",
  "utlägg anna",
  "stripe",
  "amazonmktplc",
  "kommunen göteborg",
  "spotify",
  "",
  "  ",
  "12345",
  "Café Åre",
  "nedskrivning",
  "valutaomräkning",
  "ränta skattekonto",
]
ACCOUNTS = ["4010", "6540", "7010", "7210", "6570", "5410", "6212", "5611", "7690", "8410", None, "9999", "1930"]
SELECTION_CORES = ["fortnox", "vattenfall", "jämtkraft", "themax", "beijer byggmaterial", "loopia", "telia", "ica maxi"]


def golden_rows(rng: random.Random, n: int, *, all_unsure_after: int | None = None) -> list[dict]:
  rows = []
  for i in range(1, n + 1):
    key = rng.choice(KEYS)
    if rng.random() < 0.3:
      key = f"{key} {rng.randint(1, 999)}".strip()
    label = rng.choice([*LABELS, "party", "party", "category"])
    if all_unsure_after is not None:
      label = "unsure"
    if rng.random() < 0.04:
      label = "bogus"
    rows.append(
      {
        "id": i,
        "stratum": rng.choice(["fleet", "heavy", "tail"]),
        "k": key,
        "example": key.title(),
        "n": rng.randint(3, 400),
        "cos": rng.randint(1, 30),
        "acct": rng.choice(ACCOUNTS),
        "sek": rng.randint(0, 2_000_000),
        "label": label,
      }
    )
  return rows


def selection_rows(rng: random.Random, n: int) -> list[dict]:
  prefixes = ["", "levfakt ", "leverantörsfaktura från ", "lev.fakt. ", "kvitto ", "inköp ", "faktura "]
  suffixes = ["", " ab", " (325)", " 154", " sverige ab", " eldistribution", " kundservice", " gmbh"]
  anchors = []
  for rn in range(1, n + 1):
    base = rng.choice(SELECTION_CORES)
    org = str(5560000000 + rng.randint(0, 5))
    anchor_k = rng.choice(prefixes) + base + rng.choice(suffixes)
    if rn % 11 == 0:
      anchor_k = "levfakt 2089"
    cands = []
    for _ in range(rng.randint(1, 6)):
      cb = base if rng.random() < 0.6 else rng.choice(SELECTION_CORES)
      cands.append(
        {
          "k": rng.choice(prefixes) + cb + rng.choice(suffixes),
          "example": cb.title(),
          "n": rng.randint(1, 50),
          "acct": rng.choice(ACCOUNTS),
          "org": org if rng.random() < 0.55 else str(5560000000 + rng.randint(0, 5)),
          "sim": rng.choice([1, 0.25, 0.5, round(rng.random(), 2)]),
        }
      )
    anchors.append(
      {
        "rn": rn,
        "anchor_k": anchor_k,
        "anchor_example": anchor_k.title(),
        "anchor_n": rng.randint(1, 80),
        "anchor_acct": rng.choice(ACCOUNTS),
        "anchor_org": org,
        "candidates": cands,
      }
    )
  return anchors


def write_jsonl(path: Path, rows: list[dict]) -> None:
  path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def run_ts(script: str, input_path: Path, input_flag: str, extra: list[str]) -> dict:
  tsx = PARITY / "node_modules" / ".bin" / "tsx"
  with tempfile.TemporaryDirectory() as tmp:
    out = Path(tmp) / "report.json"
    proc = subprocess.run(
      [str(tsx), f"scripts/parties/{script}", input_flag, str(input_path), "--env", "/dev/null", "--out", str(out), *extra],
      cwd=PARITY,
      check=True,
      capture_output=True,
      text=True,
    )
    report = out.read_text(encoding="utf-8")
  # dotenv 17 announces the file it loaded ("◇ injected env (0) from ..."); that line is the library's, not the script's.
  lines = [line for line in proc.stdout.splitlines(keepends=True) if not line.startswith("◇ injected env")]
  stdout = "".join(lines).replace(str(out), "<OUT>").replace(str(input_path), "<INPUT>")
  return {"report": report.replace(json.dumps(str(input_path))[1:-1], "<INPUT>"), "stdout": stdout}


def main() -> None:
  rng = random.Random(20260902)
  cases = {
    "scripts_golden": ("eval-preclassifier.ts", "--golden", golden_rows(rng, 90), [["--no-llm"]]),
    "scripts_golden_all_unsure": ("eval-preclassifier.ts", "--golden", golden_rows(rng, 24, all_unsure_after=0), [["--no-llm"]]),
    "scripts_selection": ("eval-selection.ts", "--gold", selection_rows(rng, 60), [[], ["--limit", "0"], ["--limit", "-3"]]),
  }
  for name, (script, flag, rows, variants) in cases.items():
    input_path = OUT_DIR / f"{name}.input.jsonl"
    write_jsonl(input_path, rows)
    for extra in variants:
      suffix = "" if not extra or extra == ["--no-llm"] else "_limit_" + extra[1].replace("-", "minus")
      expected = run_ts(script, input_path, flag, extra)
      expected["args"] = extra
      target = OUT_DIR / f"{name}{suffix}.expected.json.gz"
      target.write_bytes(gzip.compress((json.dumps(expected, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mtime=0))
      print(f"wrote {target.relative_to(ROOT)}")


if __name__ == "__main__":
  main()
